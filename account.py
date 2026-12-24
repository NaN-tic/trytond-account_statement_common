# This file is part of Tryton.  The COPYRIGHT file at the top level of
# this repository contains the full copyright notices and license terms.
from sql import Column
from sql.aggregate import Max

from trytond.pool import Pool, PoolMeta
from trytond.model import fields
from trytond.tools import grouped_slice, reduce_ids
from trytond.transaction import Transaction
from trytond.modules.currency.fields import Monetary


class Invoice(metaclass=PoolMeta):
    __name__ = 'account.invoice'

    @classmethod
    def paid(cls, invoices):
        StatementLine = Pool().get('account.statement.line')
        newly_paid = [i for i in invoices if i.state == 'posted']
        super().paid(invoices)
        if newly_paid:
            StatementLine.remove_reconciled(newly_paid)


class Move(metaclass=PoolMeta):
    __name__ = 'account.move'

    @classmethod
    def validate_move(cls, moves):
        if Transaction().context.get('skip_move_validation'):
            return
        super().validate_move(moves)

    @classmethod
    def _get_origin(cls):
        return super()._get_origin() + ['account.statement.origin']


class MoveLine(metaclass=PoolMeta):
    __name__ = 'account.move.line'

    payment_group = fields.Function(fields.Many2One('account.payment.group',
            'Payment Group'),
        'get_payment_fields', searcher='search_payment_group')
    payment_date = fields.Function(fields.Date('Payment Date'),
        'get_payment_fields', searcher='search_payment_date')
    debit_credit_balance = fields.Function(Monetary(
        'Debit-Credit Balance', digits=(16, 2)),
        'get_debit_credit_balance')

    @classmethod
    def check_modification(cls, mode, lines, values=None, external=False):
        if (mode == 'write'
                and not values.keys() & {'credit', 'debit', 'move'}):
            with Transaction().set_context(skip_move_validation=True):
                return super().check_modification(
                    mode, lines, values=values, external=external)
        return super().check_modification(
            mode, lines, values=values, external=external)

    @classmethod
    def get_payment_fields(cls, lines, name):
        pool = Pool()
        Payment = pool.get('account.payment')
        table = Payment.__table__()
        cursor = Transaction().connection.cursor()

        line_ids = [l.id for l in lines]
        result = {}.fromkeys(line_ids, None)

        for sub_ids in grouped_slice(line_ids, count=1000):
            query = table.select(table.line, Max(Column(table, name[8:])),
                where=((table.state != 'failed')
                    & reduce_ids(table.line, sub_ids)), group_by=table.line)
            cursor.execute(*query)
            result.update(dict(cursor.fetchall()))
        return result

    def get_debit_credit_balance(self, name):
        return self.debit - self.credit

    @classmethod
    def search_payment_group(cls, name, clause):
        return [('payments.group.rec_name',) + tuple(clause[1:])]

    @classmethod
    def search_payment_date(cls, name, clause):
        return [('payments.date',) + tuple(clause[1:])]

    @classmethod
    def _get_origin(cls):
        return super()._get_origin() + ['account.statement.origin']

    @classmethod
    def reconcile(cls, *lines_list, date=None, writeoff=None, description=None,
            delegate_to=None):
        StatementLine = Pool().get('account.statement.line')
        reconciliations = super().reconcile(*lines_list, date=date,
            writeoff=writeoff, description=description, delegate_to=delegate_to)
        StatementLine.remove_reconciled([
                line for lines in lines_list for line in lines])
        return reconciliations


class Payment(metaclass=PoolMeta):
    __name__ = 'account.payment'

    def get_rec_name(self, name):
        Invoice = Pool().get('account.invoice')

        res = super().get_rec_name(name)

        origin = self.line and self.line.move_origin
        if isinstance(origin, Invoice):
            res += f' ({origin.rec_name})'
        return res
