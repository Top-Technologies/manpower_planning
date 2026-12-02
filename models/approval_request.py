from markupsafe import Markup, escape

from odoo import Command, api, fields, models, _
from odoo.exceptions import UserError, ValidationError

from .manpower_fill import FILL_TYPES_BY_SCOPE


class ApprovalRequest(models.Model):
    _name = 'approval.request'
    _inherit = ['approval.request', 'manpower.department.target']

    is_manpower_request = fields.Boolean(
        related='category_id.is_manpower_request', store=True, index=True,
    )
    has_manpower_scope = fields.Selection(related='category_id.has_manpower_scope')
    has_manpower_department = fields.Selection(related='category_id.has_manpower_department')
    has_manpower_project = fields.Selection(related='category_id.has_manpower_project')
    has_manpower_job = fields.Selection(related='category_id.has_manpower_job')
    has_manpower_headcount = fields.Selection(
        related='category_id.has_manpower_headcount', string="Headcount Field",
    )
    has_manpower_justification = fields.Selection(related='category_id.has_manpower_justification')

    manpower_plan_id = fields.Many2one(
        'hr.manpower.plan', string="Manpower Plan", tracking=True, check_company=True,
        domain="[('company_id', '=', company_id), ('state', '=', 'approved')]",
    )
    plan_scope = fields.Selection(
        [('department', 'Department'), ('project', 'Project')],
        tracking=True,
    )
    department_id = fields.Many2one(
        'hr.department', tracking=True, check_company=True,
        domain="[('company_id', '=', company_id)]",
    )
    department_ids = fields.Many2many(
        'hr.department',
        'approval_request_manpower_department_rel',
        'request_id',
        'department_id',
        string="Departments",
        check_company=True,
        domain="[('company_id', '=', company_id)]",
    )
    # Legacy header fields kept for migration / list optional columns; new requests use lines.
    job_id = fields.Many2one(
        'hr.job', tracking=True, check_company=True,
        domain="['|', ('company_id', '=', False), ('company_id', '=', company_id)]",
    )
    contract_type_id = fields.Many2one('hr.contract.type', string="Deployment Type", tracking=True)
    date_start = fields.Date(string="Date Start", tracking=True)
    date_end = fields.Date(string="Date End", tracking=True)
    requested_headcount = fields.Integer(default=0, tracking=True)
    allowed_job_ids = fields.Many2many(
        'hr.job', compute='_compute_allowed_plan_values', compute_sudo=True,
    )
    allowed_contract_type_ids = fields.Many2many(
        'hr.contract.type', compute='_compute_allowed_plan_values', compute_sudo=True,
    )
    justification_reason = fields.Selection(
        [
            ('replacement', 'Replacement'),
            ('expansion', 'New / Expansion'),
            ('project_ramp', 'Project Ramp-up'),
        ],
        tracking=True,
    )
    manpower_line_ids = fields.One2many('manpower.request.line', 'request_id', copy=True)
    manpower_executed = fields.Boolean(copy=False, readonly=True)
    manpower_unfilled_headcount = fields.Integer(
        copy=False, readonly=True,
        help="Approved seats that HR has not yet filled or opened for recruitment.",
    )
    manpower_open_headcount = fields.Integer(
        copy=False, readonly=True,
        help="Seats sent to recruitment and not yet filled by a hired applicant.",
    )
    manpower_seat_ids = fields.One2many('manpower.request.seat', 'request_id', copy=False)

    active_plan_id = fields.Many2one(
        'hr.manpower.plan', compute='_compute_manpower_quota', compute_sudo=True,
    )
    active_plan_name = fields.Char(compute='_compute_manpower_quota', compute_sudo=True)
    planned_headcount = fields.Integer(compute='_compute_manpower_quota', compute_sudo=True)
    actual_headcount = fields.Integer(compute='_compute_manpower_quota', compute_sudo=True)
    applicant_headcount = fields.Integer(compute='_compute_manpower_quota', compute_sudo=True)
    pending_request_headcount = fields.Integer(compute='_compute_manpower_quota', compute_sudo=True)
    approved_open_headcount = fields.Integer(compute='_compute_manpower_quota', compute_sudo=True)
    pipeline_headcount = fields.Integer(compute='_compute_manpower_quota', compute_sudo=True)
    remaining_quota = fields.Integer(compute='_compute_manpower_quota', compute_sudo=True)
    forecast_balance = fields.Integer(compute='_compute_manpower_quota', compute_sudo=True)
    quota_status = fields.Selection(
        [
            ('within_plan', 'Within Plan'),
            ('exceeds_plan', 'Over-Quota / Exceeds Plan'),
            ('no_plan', 'No Active Plan Found'),
        ],
        compute='_compute_manpower_quota',
        compute_sudo=True,
    )

    @api.model_create_multi
    def create(self, vals_list):
        requests = super().create(vals_list)
        requests._materialize_project_departments()
        return requests

    def write(self, vals):
        res = super().write(vals)
        if not self.env.context.get('skip_department_materialize'):
            self._materialize_project_departments()
        return res

    def _sync_manpower_line_totals(self):
        for request in self:
            lines = request.manpower_line_ids
            request.with_context(skip_department_materialize=True).sudo().write({
                'requested_headcount': sum(lines.mapped('requested_headcount')),
                'manpower_unfilled_headcount': sum(lines.mapped('unfilled_headcount')),
                'manpower_open_headcount': sum(lines.mapped('open_headcount')),
            })

    @api.depends('manpower_plan_id', 'manpower_plan_id.line_ids')
    def _compute_allowed_plan_values(self):
        for request in self:
            lines = request.manpower_plan_id.line_ids
            request.allowed_job_ids = lines.job_id
            request.allowed_contract_type_ids = lines.contract_type_id

    @api.onchange('manpower_plan_id')
    def _onchange_manpower_plan_id(self):
        plan = self.manpower_plan_id
        if not plan:
            return
        self.plan_scope = plan.plan_scope
        self.department_mode = 'existing'
        self.new_department_name = False
        if plan.plan_scope == 'department':
            self.department_id = plan.department_id
            self.department_ids = [Command.clear()]
        else:
            self.department_id = False
            self.department_ids = [Command.set(plan.department_ids.ids)]
        allowed_jobs = plan.line_ids.job_id
        for line in self.manpower_line_ids:
            if line.job_id and line.job_id not in allowed_jobs:
                line.job_id = False
                line.contract_type_id = False
            elif line.contract_type_id and line.contract_type_id not in plan.line_ids.filtered(
                lambda item: item.job_id == line.job_id
            ).contract_type_id:
                line.contract_type_id = False
            else:
                line._sync_dates_from_plan_line()

    @api.onchange('plan_scope')
    def _onchange_plan_scope(self):
        if self.manpower_plan_id:
            return
        if self.plan_scope == 'department':
            self.department_ids = [Command.clear()]
            self.department_mode = 'existing'
            self.new_department_name = False
        elif self.plan_scope == 'project':
            self.department_id = False

    def _manpower_inputs_ready(self):
        self.ensure_one()
        if not self.is_manpower_request or not self.manpower_plan_id:
            return False
        if not self.plan_scope or not self.manpower_line_ids:
            return False
        if any(
            not line.job_id or not line.contract_type_id or not line.date_start or not line.date_end
            for line in self.manpower_line_ids
        ):
            return False
        if self.plan_scope == 'department':
            return bool(self.department_id)
        return bool(self.department_ids)

    def _manpower_zero_vals(self, is_manpower):
        return {
            'active_plan_id': False,
            'active_plan_name': False,
            'planned_headcount': 0,
            'actual_headcount': 0,
            'applicant_headcount': 0,
            'pending_request_headcount': 0,
            'approved_open_headcount': 0,
            'pipeline_headcount': 0,
            'remaining_quota': 0,
            'forecast_balance': 0,
            'quota_status': 'no_plan' if is_manpower else False,
        }

    @api.depends(
        'is_manpower_request', 'manpower_plan_id', 'plan_scope', 'department_id',
        'department_ids', 'company_id', 'request_status',
        'manpower_line_ids.job_id', 'manpower_line_ids.contract_type_id',
        'manpower_line_ids.requested_headcount',
        'manpower_line_ids.unfilled_headcount', 'manpower_line_ids.open_headcount',
    )
    def _compute_manpower_quota(self):
        for request in self:
            vals = request._manpower_zero_vals(request.is_manpower_request)
            if request._manpower_inputs_ready():
                planned = actual = applicants = pending = approved_open = own_hold = 0
                matched_any = False
                for line in request.manpower_line_ids:
                    line_vals = request._quota_vals_for_position(
                        line.job_id,
                        line.contract_type_id,
                        line.requested_headcount,
                        line.unfilled_headcount,
                        line.open_headcount,
                        exclude_line=line,
                    )
                    if line_vals['quota_status'] != 'no_plan':
                        matched_any = True
                    planned += line_vals['planned_headcount']
                    actual += line_vals['actual_headcount']
                    applicants += line_vals['applicant_headcount']
                    pending += line_vals['pending_request_headcount']
                    approved_open += line_vals['approved_open_headcount']
                    if request.request_status in ('new', 'pending'):
                        own_hold += line.requested_headcount or 0
                    elif request.request_status == 'approved':
                        own_hold += (line.open_headcount or 0) + (line.unfilled_headcount or 0)
                pipeline = applicants + pending + approved_open
                remaining = planned - actual - pipeline
                balance = remaining - own_hold
                if any(line.quota_status == 'exceeds_plan' for line in request.manpower_line_ids):
                    status = 'exceeds_plan'
                elif matched_any:
                    status = 'within_plan' if balance >= 0 else 'exceeds_plan'
                else:
                    status = 'no_plan'
                vals.update({
                    'active_plan_id': request.manpower_plan_id.id if matched_any else False,
                    'active_plan_name': request.manpower_plan_id.display_name if matched_any else False,
                    'planned_headcount': planned,
                    'actual_headcount': actual,
                    'applicant_headcount': applicants,
                    'pending_request_headcount': pending,
                    'approved_open_headcount': approved_open,
                    'pipeline_headcount': pipeline,
                    'remaining_quota': remaining,
                    'forecast_balance': balance,
                    'quota_status': status,
                })
            elif request.is_manpower_request:
                vals['forecast_balance'] = -(
                    sum(request.manpower_line_ids.mapped('requested_headcount'))
                    or request.requested_headcount
                    or 0
                )
            request.update(vals)

    def _quota_vals_for_position(
        self, job, contract_type, requested, unfilled, open_count, exclude_line=None,
    ):
        """Quota breakdown for one job + deployment type on this request."""
        self.ensure_one()
        plan = self.manpower_plan_id
        zero = {
            'planned_headcount': 0,
            'actual_headcount': 0,
            'applicant_headcount': 0,
            'pending_request_headcount': 0,
            'approved_open_headcount': 0,
            'pipeline_headcount': 0,
            'forecast_balance': 0,
            'quota_status': 'no_plan',
        }
        if not plan or not job or not contract_type or not self.plan_scope:
            return zero
        if self.plan_scope == 'department' and not self.department_id:
            return zero
        if self.plan_scope == 'project' and not self.department_ids:
            return zero
        plan_line = plan.line_ids.filtered(
            lambda item: item.job_id == job and item.contract_type_id == contract_type
        )[:1]
        actual = self._manpower_actual_headcount(job, contract_type)
        applicants = self._manpower_applicant_headcount(job)
        pending = self._manpower_pending_headcount(job, contract_type, exclude_line=exclude_line)
        approved_open = self._manpower_approved_open_headcount(
            job, contract_type, exclude_line=exclude_line,
        )
        pipeline = applicants + pending + approved_open
        planned = plan_line.planned_headcount if plan_line else 0
        if self.request_status in ('new', 'pending'):
            own_hold = requested or 0
        elif self.request_status == 'approved':
            own_hold = (open_count or 0) + (unfilled or 0)
        else:
            own_hold = 0
        remaining = planned - actual - pipeline
        balance = remaining - own_hold
        return {
            'planned_headcount': planned,
            'actual_headcount': actual,
            'applicant_headcount': applicants,
            'pending_request_headcount': pending,
            'approved_open_headcount': approved_open,
            'pipeline_headcount': pipeline,
            'forecast_balance': balance,
            'quota_status': (
                'within_plan' if plan_line and balance >= 0 else
                'exceeds_plan' if plan_line else
                'no_plan'
            ),
        }

    def _manpower_departments(self):
        self.ensure_one()
        return self.department_id if self.plan_scope == 'department' else self.department_ids

    def _manpower_actual_headcount(self, job=None, contract_type=None):
        self.ensure_one()
        job = job or self.job_id
        contract_type = contract_type or self.contract_type_id
        departments = self._manpower_departments()
        if not departments or not job or not contract_type:
            return 0
        return self.env['hr.employee'].sudo().search_count([
            ('active', '=', True),
            ('company_id', '=', self.company_id.id),
            ('job_id', '=', job.id),
            ('department_id', 'in', departments.ids),
            ('contract_type_id', '=', contract_type.id),
        ])

    def _manpower_applicant_headcount(self, job=None):
        self.ensure_one()
        job = job or self.job_id
        if not job:
            return 0
        domain = [
            ('active', '=', True),
            ('job_id', '=', job.id),
            ('company_id', '=', self.company_id.id),
            ('refuse_reason_id', '=', False),
            ('date_closed', '=', False),
            ('stage_id.hired_stage', '=', False),
        ]
        departments = self._manpower_departments()
        if departments:
            domain.append(('department_id', 'in', departments.ids))
        return self.env['hr.applicant'].search_count(domain)

    def _sibling_line_domain(self, job, contract_type, exclude_line=None):
        self.ensure_one()
        domain = [
            ('request_id.is_manpower_request', '=', True),
            ('request_id.company_id', '=', self.company_id.id),
            ('request_id.manpower_plan_id', '=', self.manpower_plan_id.id),
            ('job_id', '=', job.id),
            ('contract_type_id', '=', contract_type.id),
        ]
        if exclude_line and isinstance(exclude_line.id, int):
            domain.append(('id', '!=', exclude_line.id))
        return domain

    def _sum_sibling_lines(self, job, contract_type, extra_domain, field_name, exclude_line=None):
        self.ensure_one()
        rows = self.env['manpower.request.line']._read_group(
            self._sibling_line_domain(job, contract_type, exclude_line=exclude_line) + extra_domain,
            [],
            ['%s:sum' % field_name],
        )
        return (rows[0][0] or 0) if rows else 0

    def _manpower_pending_headcount(self, job=None, contract_type=None, exclude_line=None):
        job = job or self.job_id
        contract_type = contract_type or self.contract_type_id
        if not job or not contract_type:
            return 0
        return self._sum_sibling_lines(
            job, contract_type,
            [('request_id.request_status', '=', 'pending')],
            'requested_headcount',
            exclude_line=exclude_line,
        )

    def _manpower_approved_open_headcount(self, job=None, contract_type=None, exclude_line=None):
        job = job or self.job_id
        contract_type = contract_type or self.contract_type_id
        if not job or not contract_type:
            return 0
        recruitment = self._sum_sibling_lines(
            job, contract_type,
            [('request_id.request_status', '=', 'approved'), ('open_headcount', '>', 0)],
            'open_headcount',
            exclude_line=exclude_line,
        )
        waiting = self._sum_sibling_lines(
            job, contract_type,
            [('request_id.request_status', '=', 'approved'), ('unfilled_headcount', '>', 0)],
            'unfilled_headcount',
            exclude_line=exclude_line,
        )
        return recruitment + waiting

    def _check_manpower_ready(self):
        self.ensure_one()
        labels = []
        if not self.manpower_plan_id:
            labels.append(_("Manpower Plan"))
        elif self.manpower_plan_id.state != 'approved':
            raise ValidationError(_("Select an approved manpower plan before submitting."))
        if not self.plan_scope:
            labels.append(_("Scope"))
        if self.plan_scope == 'department' and not self.department_id:
            labels.append(_("Department"))
        if self.plan_scope == 'project' and not self.department_ids:
            labels.append(_("Department"))
        if not self.justification_reason:
            labels.append(_("Justification"))
        if not self.manpower_line_ids:
            labels.append(_("Positions"))
        if labels:
            raise ValidationError(_(
                "Complete the manpower request before submitting: %s.",
                ", ".join(labels),
            ))
        for line in self.manpower_line_ids:
            if not line.job_id or not line.contract_type_id:
                raise ValidationError(_("Each position needs a job and a deployment type."))
            if not line.date_start or not line.date_end:
                raise ValidationError(_("Each position needs a start and end date."))
            if line.date_start > line.date_end:
                raise ValidationError(_("The end date must be on or after the start date."))
            if line.requested_headcount < 1:
                raise ValidationError(_("Requested headcount must be at least 1."))
            if not line._matching_plan_line():
                raise ValidationError(_(
                    "Job %(job)s with deployment type %(deployment)s is not on manpower plan %(plan)s.",
                    job=line.job_id.display_name,
                    deployment=line.contract_type_id.display_name,
                    plan=self.manpower_plan_id.display_name,
                ))

    def action_confirm(self):
        manpower = self.filtered('is_manpower_request')
        for request in manpower:
            if request.manpower_plan_id:
                request._apply_plan_targets()
            request._check_manpower_ready()
        return super().action_confirm()

    def _apply_plan_targets(self):
        self.ensure_one()
        plan = self.manpower_plan_id
        vals = {
            'plan_scope': plan.plan_scope,
            'department_mode': 'existing',
            'new_department_name': False,
        }
        if plan.plan_scope == 'department':
            vals['department_id'] = plan.department_id.id
            vals['department_ids'] = [Command.clear()]
        else:
            vals['department_id'] = False
            vals['department_ids'] = [Command.set(plan.department_ids.ids)]
        self.with_context(skip_department_materialize=True).write(vals)

    def _sync_manpower_execution(self, previous_status):
        for request in self.filtered('is_manpower_request'):
            old = previous_status.get(request.id)
            if old != 'approved' and request.request_status == 'approved':
                request._reserve_manpower_seats()
            elif old == 'approved' and request.request_status in ('cancel', 'refused'):
                request._release_unfilled_manpower_seats()
                if request.manpower_executed:
                    request._warn_manpower_target_unchanged()

    def _reserve_manpower_seats(self):
        self.ensure_one()
        for line in self.manpower_line_ids:
            filled = len(line.seat_ids)
            unfilled = max(line.requested_headcount - filled, 0)
            line.write({'unfilled_headcount': unfilled})
        total = sum(self.manpower_line_ids.mapped('unfilled_headcount'))
        if total:
            self.message_post(body=_(
                "%(qty)s seat(s) are waiting across %(jobs)s position(s). "
                "Use Fill seats to record a project transfer, an internal transfer, "
                "a promotion, or to open the job.",
                qty=total,
                jobs=len(self.manpower_line_ids),
            ))

    def _release_unfilled_manpower_seats(self):
        self.ensure_one()
        lines = self.manpower_line_ids.filtered('unfilled_headcount')
        if not lines:
            return
        quantity = sum(lines.mapped('unfilled_headcount'))
        lines.write({'unfilled_headcount': 0})
        self.message_post(body=_(
            "%(qty)s seat(s) were still empty. They were released. "
            "Employee moves already applied were left in place.",
            qty=quantity,
        ))

    def action_fill_manpower_seats(self):
        self.ensure_one()
        if not self.env.user.has_group('hr.group_hr_user'):
            raise UserError(_("Only HR can fill manpower seats."))
        waiting = self.manpower_line_ids.filtered(lambda line: line.unfilled_headcount > 0)
        if self.request_status != 'approved' or not waiting:
            raise UserError(_("There is no empty seat to fill."))
        departments = self.department_ids
        default_department = departments.id if len(departments) == 1 else False
        wizard_lines = []
        for line in waiting:
            for _index in range(line.unfilled_headcount):
                vals = {'request_line_id': line.id}
                if default_department:
                    vals['department_id'] = default_department
                wizard_lines.append(Command.create(vals))
        wizard = self.env['manpower.request.fill'].create({
            'request_id': self.id,
            'line_ids': wizard_lines,
        })
        return {
            'type': 'ir.actions.act_window',
            'name': _('Fill seats'),
            'res_model': 'manpower.request.fill',
            'view_mode': 'form',
            'res_id': wizard.id,
            'target': 'new',
        }

    def apply_manpower_fill(self, choices):
        """choices: list of (request_line, fill_type, employee, department)."""
        self.ensure_one()
        if self.request_status != 'approved':
            raise UserError(_("Fill seats is available after the request is approved."))
        chosen = [
            (line, fill_type, employee, department)
            for line, fill_type, employee, department in choices
            if fill_type
        ]
        if not chosen:
            raise UserError(_("Choose how to fill at least one seat. An empty row stays open."))
        per_line = {}
        for line, fill_type, employee, department in chosen:
            per_line.setdefault(line, []).append((fill_type, employee, department))
        for line, items in per_line.items():
            if len(items) > line.unfilled_headcount:
                raise UserError(_(
                    "Only %(qty)s seat(s) are still open for %(job)s.",
                    qty=line.unfilled_headcount,
                    job=line.job_id.display_name,
                ))
        seen = self.env['hr.employee']
        resolved = []
        for line, fill_type, employee, department in chosen:
            target = self._target_department(fill_type, department)
            self._check_fill_choice(line, fill_type, employee, target)
            if fill_type != 'open_job' and employee in seen:
                raise UserError(_("%s is selected on more than one seat.", employee.display_name))
            if fill_type != 'open_job':
                seen |= employee
            resolved.append((line, fill_type, employee, target))
        open_by_line = {}
        for line, fill_type, employee, target in resolved:
            if fill_type == 'open_job':
                open_by_line[line] = open_by_line.get(line, 0) + 1
                self.env['manpower.request.seat'].sudo().create({
                    'request_id': self.id,
                    'line_id': line.id,
                    'fill_type': 'open_job',
                })
                continue
            self._apply_employee_fill(line, fill_type, employee, target)
            self.env['manpower.request.seat'].sudo().create({
                'request_id': self.id,
                'line_id': line.id,
                'fill_type': fill_type,
                'employee_id': employee.id,
                'department_id': target.id,
            })
        for line, items in per_line.items():
            line.sudo().write({
                'unfilled_headcount': line.unfilled_headcount - len(items),
            })
        for line, quantity in open_by_line.items():
            self._open_manpower_recruitment(line, quantity)

    def _target_department(self, fill_type, department):
        self.ensure_one()
        if fill_type == 'open_job':
            return self.env['hr.department']
        if self.plan_scope == 'department':
            return self.department_id
        if department and department in self.department_ids:
            return department
        if len(self.department_ids) == 1:
            return self.department_ids
        raise UserError(_("Choose which department receives this employee."))

    def _check_fill_choice(self, line, fill_type, employee, department):
        self.ensure_one()
        allowed = FILL_TYPES_BY_SCOPE.get(self.plan_scope, ())
        if fill_type not in allowed:
            if self.plan_scope == 'project':
                raise UserError(_("A project request accepts a project transfer, a promotion, or opening the job."))
            raise UserError(_("A department request accepts an internal transfer, a promotion, or opening the job."))
        if fill_type == 'open_job':
            return
        if not employee:
            raise UserError(_("Select the employee for this seat."))
        if not employee.active or employee.company_id != self.company_id:
            raise UserError(_("%s is not an active employee of this company.", employee.display_name))
        if self.manpower_seat_ids.filtered(lambda seat: seat.employee_id == employee):
            raise UserError(_("%s already fills a seat on this request.", employee.display_name))
        if fill_type == 'promotion':
            if employee.job_id == line.job_id:
                raise UserError(_(
                    "%(employee)s is already %(job)s. Use a transfer, or open the job.",
                    employee=employee.display_name,
                    job=line.job_id.display_name,
                ))
        elif employee.job_id != line.job_id:
            raise UserError(_(
                "%(employee)s is %(job)s. Use Promotion to change the job to %(target)s.",
                employee=employee.display_name,
                job=employee.job_id.display_name or _("without a job"),
                target=line.job_id.display_name,
            ))
        if fill_type in ('internal_transfer', 'project_transfer'):
            self._assert_not_already_in_department(line, employee, department)

    def _assert_not_already_in_department(self, line, employee, department):
        employee_sudo = employee.sudo()
        same_department = employee_sudo.department_id == department
        same_contract = (
            not line.contract_type_id
            or employee_sudo.contract_type_id == line.contract_type_id
        )
        if same_department and same_contract:
            raise UserError(_(
                "%(employee)s is already in %(department)s for this deployment type.",
                employee=employee.display_name,
                department=department.display_name,
            ))

    def _apply_employee_fill(self, line, fill_type, employee, department):
        self.ensure_one()
        vals = {'department_id': department.id}
        if line.contract_type_id:
            vals['contract_type_id'] = line.contract_type_id.id
        if fill_type == 'promotion':
            vals['job_id'] = line.job_id.id
        previous = employee.sudo().department_id
        employee.sudo().write(vals)
        if fill_type == 'promotion':
            employee.message_post(body=_(
                "Promoted to %(job)s in %(department)s from manpower request %(request)s.",
                job=line.job_id.display_name,
                department=department.display_name,
                request=self.display_name,
            ))
            self.message_post(body=_(
                "%(employee)s filled one %(job)s seat by promotion in %(department)s.",
                employee=employee.display_name,
                job=line.job_id.display_name,
                department=department.display_name,
            ))
            return
        label = _("project transfer") if fill_type == 'project_transfer' else _("internal transfer")
        employee.message_post(body=_(
            "Moved to %(department)s by %(kind)s from manpower request %(request)s.",
            department=department.display_name,
            kind=label,
            request=self.display_name,
        ))
        if previous and previous != department:
            self.message_post(body=_(
                "%(employee)s filled one %(job)s seat by %(kind)s from %(source)s to %(department)s.",
                employee=employee.display_name,
                job=line.job_id.display_name,
                kind=label,
                source=previous.display_name,
                department=department.display_name,
            ))
        else:
            self.message_post(body=_(
                "%(employee)s filled one %(job)s seat by %(kind)s to %(department)s.",
                employee=employee.display_name,
                job=line.job_id.display_name,
                kind=label,
                department=department.display_name,
            ))

    def _open_manpower_recruitment(self, line, quantity):
        self.ensure_one()
        if quantity <= 0 or not line.job_id:
            return
        job = line.job_id.sudo()
        previous = job.no_of_recruitment
        opened = previous <= 0
        if not job.active:
            job.active = True
        job.no_of_recruitment = previous + quantity
        line.sudo().write({'open_headcount': (line.open_headcount or 0) + quantity})
        self.sudo().write({'manpower_executed': True})
        link = Markup(
            '<a href="#" data-oe-model="approval.request" data-oe-id="%s">%s</a>'
        ) % (self.id, escape(self.display_name))
        sentence = _(
            "Recruitment target increased by %(qty)s, from %(old)s to %(new)s.",
            qty=quantity,
            old=previous,
            new=job.no_of_recruitment,
        )
        if opened:
            sentence = "%s %s" % (sentence, _("The job position is now open for recruitment."))
        if line.contract_type_id:
            sentence = "%s %s" % (sentence, _(
                "Deployment type: %s.",
                line.contract_type_id.display_name,
            ))
        job.message_post(body=Markup("<p>%s %s</p>") % (escape(sentence), link))
        self.message_post(body=_(
            "Recruitment target for %(job)s increased by %(qty)s.",
            job=job.display_name,
            qty=quantity,
        ))

    def _warn_manpower_target_unchanged(self):
        self.ensure_one()
        jobs = self.manpower_line_ids.filtered('open_headcount').job_id
        body = _(
            "This manpower request left the approved state. Recruitment targets were left unchanged; "
            "%(open)s approved seat(s) are still open on this request.",
            open=self.manpower_open_headcount,
        )
        self.message_post(body=body)
        for job in jobs:
            job.sudo().message_post(body=body)

    def action_open_active_plan(self):
        self.ensure_one()
        plan = self.manpower_plan_id or self.active_plan_id
        if not plan:
            raise UserError(_("No manpower plan is linked to this request."))
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'hr.manpower.plan',
            'view_mode': 'form',
            'res_id': plan.id,
        }

    @api.model
    def _migrate_manpower_header_lines(self):
        """Move legacy single-job header fields onto manpower.request.line rows."""
        Request = self.sudo().search([
            ('is_manpower_request', '=', True),
            ('job_id', '!=', False),
        ])
        Line = self.env['manpower.request.line'].sudo()
        Seat = self.env['manpower.request.seat'].sudo()
        for request in Request:
            if request.manpower_line_ids:
                continue
            # Read seat totals before line create syncs them from empty defaults.
            unfilled = request.manpower_unfilled_headcount or 0
            open_count = request.manpower_open_headcount or 0
            requested = request.requested_headcount or 1
            plan = request.manpower_plan_id
            line = Line.create({
                'request_id': request.id,
                'job_id': request.job_id.id,
                'contract_type_id': request.contract_type_id.id if request.contract_type_id else False,
                'date_start': request.date_start or (plan.date_start if plan else False),
                'date_end': request.date_end or (plan.date_end if plan else False),
                'requested_headcount': requested,
                'unfilled_headcount': unfilled,
                'open_headcount': open_count,
            })
            seats = Seat.search([('request_id', '=', request.id), ('line_id', '=', False)])
            if seats:
                seats.write({'line_id': line.id})
