import unittest
from datetime import date
from decimal import Decimal

from proteus import Model
from trytond.modules.account.tests.tools import create_chart
from trytond.modules.company.tests.tools import create_company
from trytond.tests.test_tryton import drop_db
from trytond.tests.tools import activate_modules
from trytond.transaction import Transaction


class TestStatementImport(unittest.TestCase):

    def setUp(self):
        drop_db()
        super().setUp()

    def tearDown(self):
        drop_db()
        super().tearDown()

    def test(self):
        config = activate_modules(
            'account_statement_common', create_company, create_chart)
        Module = Model.get('ir.module')
        connector, = Module.find([
            ('name', '=', 'account_statement_enable_banking')])
        self.assertEqual(connector.state, 'not activated')
        Journal = Model.get('account.statement.journal')
        self.assertNotIn('enable_banking_session', Journal._fields)

        Account = Model.get('account.account')
        cash, = Account.find([
            ('name', '=', 'Cash and Cash Equivalents')], limit=1)
        AccountJournal = Model.get('account.journal')
        account_journal, = AccountJournal.find([('code', '=', 'STA')], limit=1)
        Sequence = Model.get('ir.sequence')
        sequence, = Sequence.find([
            ('name', '=', 'Account Statement Origin')], limit=1)
        journal = Journal(name='Imported Bank', journal=account_journal,
            account=cash, validation='balance',
            account_statement_origin_sequence=sequence)
        journal.save()
        other_journal = Journal(name='Other Bank', journal=account_journal,
            account=cash, validation='balance', search_suggestions=False,
            account_statement_origin_sequence=sequence)
        other_journal.save()

        with Transaction().start(config.database_name, config.user,
                context=config.context,
                _lock_tables=['account_statement_journal', 'ir_sequence']):
            Journal = config.pool.get('account.statement.journal')
            Origin = config.pool.get('account.statement.origin')
            Queue = config.pool.get('ir.queue')
            journal = Journal(journal.id)
            other_journal = Journal(other_journal.id)
            today = date.today()
            statement = journal.create_import_statement(today, today)
            transaction = {
                'entry_reference': 'external-1',
                'date': today,
                'amount': Decimal('42.35'),
                'description': 'Customer payment',
                'information': {'remittance_information': 'Invoice 123'},
                }
            origins = journal.import_statement_transactions(
                statement, [transaction, transaction])
            self.assertEqual(len(origins), 1)
            journal.finish_import_statement(statement, origins)
            origin, = origins
            self.assertEqual(origin.state, 'registered')
            self.assertFalse(origin.synchronized)
            self.assertTrue(origin.number)
            self.assertEqual(origin.remittance_information, 'Invoice 123')
            self.assertEqual(statement.end_balance, Decimal('42.35'))
            tasks = [task for task in Queue.search([])
                if task.data['model'] == 'account.statement.origin']
            self.assertEqual(len(tasks), 1)

            # Additional bank information does not create a second origin.
            enriched = dict(transaction, information={
                **transaction['information'], 'creditor_name': 'Supplier'})
            repeated = journal.create_import_statement(today, today)
            origins = journal.import_statement_transactions(
                repeated, [enriched])
            self.assertEqual(origins, [])
            journal.finish_import_statement(repeated, origins)
            self.assertEqual(Origin(origin.id).information,
                enriched['information'])
            self.assertEqual(repeated.state, 'posted')
            self.assertEqual(repeated.end_balance, Decimal('42.35'))

            # References from independent bank accounts must not collide.
            other = other_journal.create_import_statement(today, today)
            tagged = dict(transaction, information={
                **transaction['information'], 'tags': ['payment']})
            origins = other_journal.import_statement_transactions(
                other, [tagged])
            other_journal.finish_import_statement(other, origins)
            self.assertEqual(len(origins), 1)
            self.assertEqual(Origin.search_count([
                ('entry_reference', '=', 'external-1')]), 2)

            # Dict storage removes duplicate tags. Recheck before numbering,
            # keeping new information without creating a duplicate.
            original, = origins
            repeated = other_journal.create_import_statement(today, today)
            normalized = dict(tagged, information={
                **tagged['information'], 'tags': ['payment', 'payment'],
                'creditor_name': 'Supplier'})
            following = dict(transaction, entry_reference='external-2')
            new, = other_journal.import_statement_transactions(
                repeated, [normalized, following])
            self.assertEqual(int(new.number), int(original.number) + 1)
            self.assertEqual(new.entry_reference, 'external-2')
            self.assertEqual(Origin.search_count([
                ('entry_reference', '=', 'external-1')]), 2)
            original = Origin(original.id)
            self.assertEqual(original.information['creditor_name'], 'Supplier')
            self.assertFalse(original.review_details)
            other_journal.finish_import_statement(repeated, [new])

            # New keys do not hide changed or missing original information.
            for information, detail in [
                    ({**transaction['information'], 'creditor_name': 'Other',
                        'debtor_name': 'Customer'},
                        "creditor_name: 'Supplier' → 'Other'"),
                    ({'remittance_information': 'Invoice 456',
                        'creditor_name': 'Supplier'},
                        "remittance_information: 'Invoice 123' → 'Invoice 456'"),
                    ({'creditor_name': 'Supplier'},
                        "remittance_information: 'Invoice 123' → ∅")]:
                revised = journal.create_import_statement(today, today)
                conflict, = journal.import_statement_transactions(revised,
                    [dict(transaction, information=information)])
                self.assertEqual(conflict.review_state, 'discrepancy')
                self.assertIn(origin, conflict.review_origins)
                self.assertIn(detail, conflict.review_details)
                self.assertIn(detail, Origin(origin.id).review_details)
                journal.finish_import_statement(revised, [conflict])
