from odoo import api, fields, models, _
from odoo.exceptions import ValidationError

from .hr_manpower_plan import DEPLOYMENT_LOCATION_SELECTION


class ManpowerRequestLine(models.Model):
    _name = 'manpower.request.line'
    _description = 'Manpower request position'
    _order = 'id'

    request_id = fields.Many2one(
        'approval.request', required=True, ondelete='cascade', index=True,
    )
    company_id = fields.Many2one(related='request_id.company_id', store=True, index=True)
    manpower_plan_id = fields.Many2one(related='request_id.manpower_plan_id')
    allowed_job_ids = fields.Many2many(related='request_id.allowed_job_ids')
    job_id = fields.Many2one(
        'hr.job', required=True, check_company=True,
        domain="[('id', 'in', allowed_job_ids)]",
    )
    allowed_contract_type_ids = fields.Many2many(
        'hr.contract.type', compute='_compute_allowed_contract_type_ids',
    )
    contract_type_id = fields.Many2one(
        'hr.contract.type', string="Deployment Type",
        domain="[('id', 'in', allowed_contract_type_ids)]",
    )
    deployment_location = fields.Selection(
        DEPLOYMENT_LOCATION_SELECTION,
        string="Deployment Location",
    )
    date_start = fields.Date(string="Date Start")
    date_end = fields.Date(string="Date End")
    requested_headcount = fields.Integer(default=1, required=True)
    unfilled_headcount = fields.Integer(copy=False, readonly=True)
    open_headcount = fields.Integer(copy=False, readonly=True)
    seat_ids = fields.One2many('manpower.request.seat', 'line_id', copy=False)

    planned_headcount = fields.Integer(compute='_compute_line_quota')
    actual_headcount = fields.Integer(compute='_compute_line_quota')
    pipeline_headcount = fields.Integer(compute='_compute_line_quota')
    forecast_balance = fields.Integer(compute='_compute_line_quota')
    quota_status = fields.Selection(
        [
            ('within_plan', 'Within Plan'),
            ('exceeds_plan', 'Over-Quota / Exceeds Plan'),
            ('no_plan', 'No Active Plan Found'),
        ],
        compute='_compute_line_quota',
    )

    _requested_headcount_positive = models.Constraint(
        'CHECK(requested_headcount >= 1)',
        'Requested headcount must be at least 1.',
    )
    _job_contract_unique = models.UniqueIndex(
        '(request_id, job_id, contract_type_id)',
        'Each job and deployment type can appear only once on a request.',
    )

    @api.depends('manpower_plan_id', 'manpower_plan_id.line_ids', 'job_id')
    def _compute_allowed_contract_type_ids(self):
        for line in self:
            plan_lines = line.manpower_plan_id.line_ids
            if line.job_id:
                plan_lines = plan_lines.filtered(lambda item: item.job_id == line.job_id)
            line.allowed_contract_type_ids = plan_lines.contract_type_id

    @api.onchange('job_id')
    def _onchange_job_id(self):
        if self.contract_type_id and self.contract_type_id not in self.allowed_contract_type_ids:
            self.contract_type_id = False
        self._sync_dates_from_plan_line()

    @api.onchange('contract_type_id')
    def _onchange_contract_type_id(self):
        self._sync_dates_from_plan_line()

    def _sync_dates_from_plan_line(self):
        plan_line = self._matching_plan_line()
        if plan_line:
            self.date_start = plan_line.date_start
            self.date_end = plan_line.date_end
            if plan_line.deployment_location:
                self.deployment_location = plan_line.deployment_location
        elif self.manpower_plan_id:
            self.date_start = self.manpower_plan_id.date_start
            self.date_end = self.manpower_plan_id.date_end

    @api.constrains('date_start', 'date_end')
    def _check_dates(self):
        for line in self:
            if line.date_start and line.date_end and line.date_start > line.date_end:
                raise ValidationError(_("The end date must be on or after the start date."))

    @api.constrains('job_id', 'contract_type_id', 'manpower_plan_id')
    def _check_on_plan(self):
        for line in self:
            if line.manpower_plan_id and not line._matching_plan_line():
                raise ValidationError(_(
                    "Job %(job)s with deployment type %(deployment)s is not on plan %(plan)s.",
                    job=line.job_id.display_name,
                    deployment=line.contract_type_id.display_name,
                    plan=line.manpower_plan_id.display_name,
                ))

    def _matching_plan_line(self):
        self.ensure_one()
        plan = self.manpower_plan_id
        if not plan or not self.job_id or not self.contract_type_id:
            return self.env['hr.manpower.plan.line']
        return plan.line_ids.filtered(
            lambda item: item.job_id == self.job_id and item.contract_type_id == self.contract_type_id
        )[:1]

    @api.model_create_multi
    def create(self, vals_list):
        lines = super().create(vals_list)
        lines.request_id._sync_manpower_line_totals()
        return lines

    def write(self, vals):
        res = super().write(vals)
        if any(key in vals for key in (
            'requested_headcount', 'unfilled_headcount', 'open_headcount', 'request_id',
        )):
            self.request_id._sync_manpower_line_totals()
        return res

    def unlink(self):
        requests = self.request_id
        res = super().unlink()
        requests._sync_manpower_line_totals()
        return res

    @api.depends(
        'request_id', 'request_id.request_status', 'request_id.manpower_plan_id',
        'job_id', 'contract_type_id', 'requested_headcount', 'unfilled_headcount',
        'open_headcount',
    )
    def _compute_line_quota(self):
        for line in self:
            vals = line.request_id._quota_vals_for_position(
                line.job_id,
                line.contract_type_id,
                line.requested_headcount,
                line.unfilled_headcount,
                line.open_headcount,
                exclude_line=line,
            ) if line.request_id else {
                'planned_headcount': 0,
                'actual_headcount': 0,
                'pipeline_headcount': 0,
                'forecast_balance': 0,
                'quota_status': 'no_plan',
            }
            line.planned_headcount = vals['planned_headcount']
            line.actual_headcount = vals['actual_headcount']
            line.pipeline_headcount = vals['pipeline_headcount']
            line.forecast_balance = vals['forecast_balance']
            line.quota_status = vals['quota_status']
