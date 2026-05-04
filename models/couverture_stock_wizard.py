from odoo import models, fields, api
from odoo.exceptions import UserError
from datetime import timedelta
import io
import base64
import xlsxwriter


class CouvertureStockWizard(models.TransientModel):
    _name = 'couverture.stock.wizards'
    _description = 'Assistant de calcul de couverture de stock'

    date_start = fields.Datetime(string="Date début", required=True)
    date_end = fields.Datetime(string="Date fin", required=True)
    couverture_cible = fields.Integer(string="Couverture cible (jours)")
    marge_livraison = fields.Integer(string="Marge de livraison (jours)")

    company_id = fields.Many2one(
        'res.company',
        string='Societe',
        required=True,
        readonly=True,
        default=lambda self: self.env.company
    )

    auto_recalcul = fields.Boolean(
        string="Recalcul automatique",
        default=True,
        help="Recalcule automatiquement quand la société ou les paramètres changent"
    )

    update_mode = fields.Selection([
        ('replace', 'Remplacer toutes les données'),
        ('smart', 'Mise à jour intelligente (recommandé)')
    ], string="Mode de mise à jour", default='smart',
        help="Remplacer: supprime tout et recrée\nIntelligente: met à jour seulement les changements")

    @api.onchange('date_start', 'date_end')
    def _onchange_set_default_couverture_cible(self):
        if self.date_start and self.date_end and self.date_start <= self.date_end:
            self.couverture_cible = (self.date_end - self.date_start).days

    @api.onchange('company_id')
    def _onchange_company_id(self):
        if self.auto_recalcul and self.company_id and self.date_start and self.date_end:
            self._auto_recalcul()

    @api.onchange('date_start', 'date_end', 'couverture_cible')
    def _onchange_dates_or_target(self):
        if self.auto_recalcul and self.company_id and self.date_start and self.date_end:
            self._auto_recalcul()

    @api.onchange('marge_livraison')
    def _onchange_marge_livraison(self):
        if self.auto_recalcul and self.company_id and self.date_start and self.date_end:
            self._auto_recalcul()

    def _auto_recalcul(self):
        try:
            if not self.date_start or not self.date_end or not self.company_id:
                return
            if self.date_start > self.date_end:
                return {
                    'warning': {
                        'title': 'Dates invalides',
                        'message': 'La date de début doit être antérieure à la date de fin.'
                    }
                }
            if self.update_mode == 'smart':
                self._perform_smart_update()
            else:
                self._perform_calculation()
        except Exception:
            pass

    def _build_query(self):
        """
        Retourne la requête SQL commune aux deux méthodes.
        La CTE ventes_par_produit utilise pos_order_line.product_id
        qui est un product.product → cohérent avec pp.id dans le SELECT principal.
        """
        return """
            WITH ventes_par_produit AS (
                SELECT
                    pol.product_id,                  -- product.product ✅
                    SUM(pol.qty) AS total_vendu       -- qty négative = remboursement géré
                FROM pos_order_line pol
                JOIN pos_order po ON po.id = pol.order_id
                WHERE po.state IN ('done', 'invoiced')
                  AND po.date_order BETWEEN %s AND %s
                  AND po.company_id = %s
                GROUP BY pol.product_id
                HAVING SUM(pol.qty) > 0              -- exclure les produits avec retours nets
            )
            SELECT
                pp.id                                        AS product_id,
                pt.name                                      AS product_name,
                pp.barcode                                   AS product_barcode,
                rc.id                                        AS company_id,
                rc.name                                      AS company_name,
                COALESCE(SUM(sq.quantity), 0)                AS total_en_stock,
                COALESCE(v.total_vendu, 0)                   AS total_vendu,
                ROUND(COALESCE(v.total_vendu, 0)::numeric / %s, 2) AS vmj,
                CASE
                    WHEN COALESCE(v.total_vendu, 0) = 0 THEN 0
                    ELSE ROUND(
                        COALESCE(SUM(sq.quantity), 0)::numeric
                        / (COALESCE(v.total_vendu, 0)::numeric / %s),
                    2)
                END                                          AS couverture_stock_en_jours,
                %s                                           AS couverture_cible,
                string_agg(DISTINCT sl.complete_name, ', ') AS location_name
            FROM product_product pp
            JOIN product_template pt ON pt.id = pp.product_tmpl_id
            JOIN res_company rc ON rc.id = %s
            LEFT JOIN stock_quant sq
                   ON sq.product_id = pp.id
                  AND sq.company_id = rc.id
                  AND sq.location_id IN (
                      SELECT id FROM stock_location
                      WHERE usage = 'internal'
                        AND company_id = rc.id
                  )
            LEFT JOIN stock_location sl ON sl.id = sq.location_id
            LEFT JOIN ventes_par_produit v ON v.product_id = pp.id   -- jointure sur product.product ✅
            WHERE pt.active = TRUE
              AND pt.type = 'product'
            GROUP BY pp.id, pt.name, pp.barcode, v.total_vendu, rc.id, rc.name
            ORDER BY pt.name
        """

    def _build_params(self, company_id, delta_days):
        """Paramètres dans l'ordre exact des %s de _build_query."""
        return (
            self.date_start,        # CTE : po.date_order >= date_start
            self.date_end,          # CTE : po.date_order <= date_end
            company_id,             # CTE : po.company_id
            delta_days,             # VMJ  : diviseur
            delta_days,             # couverture : diviseur
            self.couverture_cible,  # couverture_cible
            company_id,             # rc.id
        )

    def _compute_record_data(self, data):
        """Calcule qte_a_commander et injecte marge_livraison dans le dict."""
        vmj   = data.get('vmj') or 0
        stock = data.get('total_en_stock') or 0
        cible = self.couverture_cible or 0
        marge = vmj * (self.marge_livraison or 0)

        qte = (vmj * cible) - (stock - marge) if stock > marge else vmj * cible

        data['qte_a_commander'] = max(0, round(qte, 2))
        data['marge_livraison'] = self.marge_livraison or 0
        return data

    def _fetch_rows(self, company_id, delta_days, lang):
        """Exécute la requête et retourne une liste de dicts prêts à l'emploi."""
        self.env.cr.execute(
            self._build_query(),
            self._build_params(company_id, delta_days)
        )
        rows    = self.env.cr.fetchall()
        columns = [desc[0] for desc in self.env.cr.description]

        result = []
        for row in rows:
            data = dict(zip(columns, row))
            name = data.get('product_name')
            if isinstance(name, dict):
                data['product_name'] = name.get(lang) or next(iter(name.values()))
            result.append(self._compute_record_data(data))
        return result

    # ------------------------------------------------------------------
    # MODE REPLACE
    # ------------------------------------------------------------------
    def _perform_calculation(self):
        domain = [('company_id', '=', self.company_id.id)]
        existing = self.env['couverture.stock'].search(domain)
        if existing:
            existing.unlink()

        company_id  = self.company_id.id
        delta_days  = max(1, (self.date_end - self.date_start).days)
        lang        = self.env.lang or 'fr_FR'

        records = self._fetch_rows(company_id, delta_days, lang)
        if records:
            self.env['couverture.stock'].create(records)

    # ------------------------------------------------------------------
    # MODE SMART UPDATE
    # ------------------------------------------------------------------
    def _perform_smart_update(self):
        company_id  = self.company_id.id
        delta_days  = max(1, (self.date_end - self.date_start).days)
        lang        = self.env.lang or 'fr_FR'

        new_rows = self._fetch_rows(company_id, delta_days, lang)

        existing_records   = self.env['couverture.stock'].search([('company_id', '=', company_id)])
        # product_id dans couverture.stock doit être Many2one('product.product') ✅
        existing_by_product = {
            rec.product_id.id: rec
            for rec in existing_records
            if rec.product_id
        }

        updated_product_ids = []
        records_to_create   = []

        for data in new_rows:
            product_id      = data.get('product_id')
            existing_record = existing_by_product.get(product_id)

            if existing_record:
                existing_record.write(data)
                updated_product_ids.append(product_id)
            else:
                records_to_create.append(data)
                updated_product_ids.append(product_id)

        if records_to_create:
            self.env['couverture.stock'].create(records_to_create)

        # Supprimer les enregistrements dont le produit n'est plus dans les résultats
        to_delete = existing_records.filtered(
            lambda r: r.product_id and r.product_id.id not in updated_product_ids
        )
        if to_delete:
            to_delete.unlink()

    # ------------------------------------------------------------------
    # ACTIONS
    # ------------------------------------------------------------------
    def action_lancer_calcul(self):
        self.ensure_one()
        if self.date_start > self.date_end:
            raise UserError("La date de début doit être antérieure à la date de fin.")

        if self.update_mode == 'smart':
            self._perform_smart_update()
        else:
            self._perform_calculation()

        return {
            'type': 'ir.actions.act_window',
            'name': f'Couverture Stock - {self.company_id.name}',
            'res_model': 'couverture.stock',
            'view_mode': 'tree,pivot,graph',
            'target': 'current',
            'context': {
                'default_company_id': self.company_id.id,
                'search_default_company_id': self.company_id.id,
            }
        }

    def action_voir_resultats(self):
        self.ensure_one()
        domain = [('company_id', '=', self.company_id.id)]
        existing_records = self.env['couverture.stock'].search(domain)
        if existing_records:
            existing_records.unlink()

        if self.update_mode == 'smart':
            self._perform_smart_update()
        else:
            self._perform_calculation()

        return {
            'type': 'ir.actions.act_window',
            'name': f'Couverture Stock - {self.company_id.name}',
            'res_model': 'couverture.stock',
            'view_mode': 'tree,pivot,graph',
            'target': 'current',
            'context': {
                'default_company_id': self.company_id.id,
                'search_default_company_id': self.company_id.id,
            },
            'domain': domain,
        }

    def export_xlsx(self):
        buffer    = io.BytesIO()
        workbook  = xlsxwriter.Workbook(buffer)
        worksheet = workbook.add_worksheet("Couverture Stock")

        headers = ['Produit', 'Code Barre', 'Stock', 'Total Vendu', 'VMJ', 'Couverture (jours)', 'Qté à Commander']
        for col_num, header in enumerate(headers):
            worksheet.write(0, col_num, header)

        records = self.env['couverture.stock'].search([('company_id', '=', self.company_id.id)])
        for row_num, record in enumerate(records, start=1):
            worksheet.write(row_num, 0, record.product_name)
            worksheet.write(row_num, 1, record.product_barcode)
            worksheet.write(row_num, 2, record.total_en_stock)
            worksheet.write(row_num, 3, record.total_vendu)
            worksheet.write(row_num, 4, record.vmj)
            worksheet.write(row_num, 5, record.couverture_stock_en_jours)
            worksheet.write(row_num, 6, record.qte_a_commander)

        workbook.close()
        buffer.seek(0)

        export_data = base64.b64encode(buffer.read())
        filename    = f"Couverture_Stock_{self.company_id.name}.xlsx"

        export_file = self.env['ir.attachment'].create({
            'name': filename,
            'type': 'binary',
            'datas': export_data,
            'res_model': self._name,
            'res_id': self.id,
            'mimetype': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        })

        return {
            'type': 'ir.actions.act_url',
            'url': f'/web/content/{export_file.id}?download=true',
            'target': 'self',
        }