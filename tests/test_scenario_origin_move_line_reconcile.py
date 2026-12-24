import datetime as dt
import unittest
from decimal import Decimal
from unittest.mock import patch

from proteus import Model, Wizard
from trytond.modules.account.tests.tools import (
    create_chart, create_fiscalyear, get_accounts)
from trytond.modules.account_invoice.tests.tools import (
    create_payment_term, set_fiscalyear_invoice_sequences)
from trytond.modules.company.tests.tools import create_company
from trytond.tests.test_tryton import drop_db
from trytond.tests.tools import activate_modules


class Test(unittest.TestCase):

    def setUp(self):
        drop_db()
        super().setUp()

    def tearDown(self):
        drop_db()
        super().tearDown()

    def test(self):
        today = dt.date.today()

        config = activate_modules(
            ['account_statement_common', 'account_invoice'],
            create_company, create_chart)

        fiscalyear = set_fiscalyear_invoice_sequences(
            create_fiscalyear(today=today))
        fiscalyear.click('create_period')

        Account = Model.get('account.account')
        accounts = get_accounts()
        receivable = accounts['receivable']
        revenue = accounts['revenue']
        cash, = Account.find([
                ('code', '=', '1.1.1000'),
                ], limit=1)

        Party = Model.get('party.party')
        customer = Party(name='Customer')
        customer.save()

        payment_term = create_payment_term()
        payment_term.save()

        Invoice = Model.get('account.invoice')
        invoice = Invoice(type='out')
        invoice.party = customer
        invoice.payment_term = payment_term
        invoice_line = invoice.lines.new()
        invoice_line.quantity = 1
        invoice_line.unit_price = Decimal('142.50')
        invoice_line.account = revenue
        invoice_line.description = 'Test'
        invoice.click('post')
        self.assertEqual(invoice.state, 'posted')

        move_line, = [l for l in invoice.lines_to_pay if l.reconciliation is None]

        StatementJournal = Model.get('account.statement.journal')
        Statement = Model.get('account.statement')
        AccountJournal = Model.get('account.journal')
        Sequence = Model.get('ir.sequence')
        account_statement_origin_sequence, = Sequence.find([
            ('name', '=', 'Account Statement Origin'),
            ], limit=1)
        account_journal, = AccountJournal.find([('code', '=', 'STA')], limit=1)
        statement_journal = StatementJournal(
            name='Test',
            journal=account_journal,
            account=cash,
            validation='number_of_lines',
            apply_suggestions=True,
            account_statement_origin_sequence=account_statement_origin_sequence,
            )
        statement_journal.save()

        statement = Statement(name='move line origin')
        statement.journal = statement_journal
        statement.number_of_lines = 2

        origin = statement.origins.new()
        origin.date = today
        origin.amount = Decimal('142.50')
        origin.party = customer

        pending_origin = statement.origins.new()
        pending_origin.date = today
        pending_origin.amount = Decimal('1.00')
        pending_origin.party = customer

        statement.click('validate_statement')

        origin, pending_origin = statement.origins
        SuggestedLine = Model.get('account.statement.origin.suggested.line')
        # Only the server creates suggestions with a read-only type.
        # Apply them and exercise the rest of the workflow as the user.
        SuggestedLine._fields['type']['readonly'] = False
        suggestion = SuggestedLine(origin=pending_origin, type='balance-invoice',
            party=customer, account=receivable, related_to=invoice,
            amount=origin.amount, date=today)
        with patch.object(config, 'user', 0):
            suggestion.save()
        suggestion.click('use')

        replacement = Party(name=customer.name)
        replacement.save()
        replace = Wizard('party.replace', [customer])
        replace.form.destination = replacement
        replace.execute('replace')
        customer = replacement
        suggestion.reload()
        self.assertEqual(suggestion.party, customer)
        pending_origin.reload()
        original, = pending_origin.lines
        self.assertEqual(original.party, customer)

        # A payee removed after the suggestion was used invalidates its domain.
        party = Party(name='Alternative payee')
        party.save()
        invoice.reload()
        invoice.alternative_payees.append(party)
        invoice.save()
        obsolete = SuggestedLine(origin=pending_origin, type='balance-invoice',
            party=party, account=receivable, related_to=invoice,
            amount=origin.amount, date=today)
        with patch.object(config, 'user', 0):
            obsolete.save()
        obsolete.click('use')
        invoice.alternative_payees.pop()
        invoice.save()
        pending_origin.reload()
        obsolete_line, = [l for l in pending_origin.lines if l.party == party]
        obsolete_line.delete()
        pending_origin.reload()
        remaining, = pending_origin.lines
        self.assertEqual(remaining, original)
        self.assertEqual(remaining.related_to, invoice)
        self.assertIsNone(remaining.suggested_line)
        self.assertNotIn(suggestion, pending_origin.suggested_lines)
        self.assertNotIn(obsolete, pending_origin.suggested_lines)
        # The move line is reconciled first and the invoice becomes paid
        # afterwards. The combination must not leave an empty parent.
        move_line.reload()
        combination = SuggestedLine(origin=pending_origin,
            type='combination-all', amount=origin.amount, date=today)
        for related in [move_line, invoice]:
            combination.childs.new(origin=pending_origin, party=customer,
                account=receivable, related_to=related,
                amount=origin.amount / 2, date=today)
        with patch.object(config, 'user', 0):
            combination.save()
        combination.click('use')
        pending_origin.reload()
        self.assertEqual(len(pending_origin.lines), 3)
        origin.reload()
        line = origin.lines.new()
        line.date = today
        line.party = customer
        line.account = receivable
        line.related_to = move_line

        self.assertEqual(line.amount, Decimal('142.50'))

        origin.click('post')

        origin.reload()
        pending_origin.reload()
        statement.reload()
        invoice.reload()
        move_line.reload()

        self.assertEqual(origin.state, 'posted')
        self.assertEqual(pending_origin.state, 'registered')
        self.assertEqual(statement.state, 'validated')
        self.assertEqual(origin.lines[0].related_to.id, move_line.id)
        self.assertIsNotNone(move_line.reconciliation)
        self.assertEqual(invoice.state, 'paid')
        self.assertFalse(pending_origin.lines)
        self.assertFalse(pending_origin.suggested_lines)

        # A returned receipt can still reference the paid invoice.
        returned = pending_origin.lines.new()
        returned.date = today
        returned.party = customer
        returned.account = receivable
        returned.show_paid_invoices = True
        returned.related_to = invoice
        pending_origin.save()
        returned_invoice = invoice

        # Pay a second invoice directly, in two instalments.
        invoice, = invoice.duplicate()
        invoice.click('post')
        self.assertEqual(invoice.amount_to_pay, Decimal('142.50'))
        statement = Statement(name='partial payments', journal=statement_journal)
        statement.number_of_lines = 2
        for amount in ['42.50', '100.00']:
            payment = statement.origins.new()
            payment.date = today
            payment.amount = Decimal(amount)
            payment.party = customer
        statement.click('validate_statement')
        suggestion = SuggestedLine(origin=pending_origin, type='balance-invoice',
            party=customer, account=receivable, related_to=invoice,
            amount=Decimal('142.50'), date=today)
        with patch.object(config, 'user', 0):
            suggestion.save()
        suggestion.click('use')
        first, last = statement.origins

        # When the invoice is settled, another pending origin should
        # automatically use the next matching invoice.
        Origin = Model.get('account.statement.origin')
        Origin._fields['information']['readonly'] = False
        alternative, = invoice.duplicate()
        alternative.click('post')
        other = Origin(statement=pending_origin.statement, date=today,
            amount=Decimal('142.50'), information={
                'debtor_name': customer.name,
                'remittance_information': alternative.number,
                })
        other.save()
        candidate = SuggestedLine(origin=other, type='balance-invoice',
            party=customer, account=receivable, related_to=invoice,
            amount=other.amount, date=today)
        with patch.object(config, 'user', 0):
            candidate.save()
        candidate.click('use')
        for payment in [first, last]:
            instalment = SuggestedLine(origin=payment, type='balance-invoice',
                party=customer, account=receivable, related_to=invoice,
                amount=payment.amount, date=today)
            with patch.object(config, 'user', 0):
                instalment.save()
            instalment.click('use')
            payment.reload()
            payment.click('post')
            pending_origin.reload()
            invoice.reload()
            if payment == first:
                self.assertEqual(invoice.state, 'posted')
                self.assertEqual(invoice.amount_to_pay, last.amount)
                self.assertIn(invoice, [l.related_to for l in pending_origin.lines])
                self.assertEqual(pending_origin.suggested_lines[0], suggestion)
        self.assertEqual(invoice.state, 'paid')
        other.reload()
        self.assertEqual(len(other.lines), 1,
            [(s.type, s.weight, s.related_to) for s in other.suggested_lines])
        replacement_line, = other.lines
        self.assertEqual(replacement_line.related_to, alternative)
        self.assertNotIn(candidate, other.suggested_lines)
        returned, = pending_origin.lines
        self.assertTrue(returned.show_paid_invoices)
        self.assertEqual(returned.related_to, returned_invoice)
        self.assertFalse(pending_origin.suggested_lines)
        for payment in [first, last]:
            payment.reload()
            self.assertEqual(payment.lines[0].related_to, invoice)
