# This file is part of Tryton.  The COPYRIGHT file at the top level of
# this repository contains the full copyright notices and license terms.
from collections import defaultdict
from datetime import datetime
from decimal import Decimal

import trytond.config as config
from trytond.cache import Cache
from trytond.exceptions import UserError
from trytond.i18n import gettext
from trytond.model import ModelSQL, ModelView, fields, Unique
from trytond.pool import Pool, PoolMeta
from trytond.pyson import Eval, Id
from trytond.transaction import Transaction

QUEUE_NAME = config.get('account_statement_common', 'queue_name',
    default=config.get('enable_banking', 'queue_name', default='default'))

DEFAULT_WEIGHTS = {
    'based-on-match': 10,
    'combination-escape-threshold': 130,
    'date-match': 20,
    'escape-threshold': 150,
    'move-line-max-count': 5,
    'combination-all-max-count': 3,
    'combination-line-penalty': 5,
    'combination-party-penalty': 20,
    'auto-use-margin': 20,
    'number-match': 80,
    'origin-delta-days': 365,
    'origin-similarity': 80,
    'origin-similarity-threshold': 50,
    'party-match': 40,
    'party-uniformity': 10,
    'max-suggestion-count': 10,
    # 100,000 combinations take between 0.02 and 0.1 seconds on a laptop.
    # This may be computed up to 20 times per origin.
    'target-combinations': 100_000,
    'type-combination-party': 105,
    'type-combination-all': 40,
    'type-payment-group': 130,
    'type-payment': 120,
    'type-origin': 100,
    'type-balance': 90,
    'type-balance-invoice': 90,
    'type-sale': 102,
    'type-invoice': 102,
    }


class JournalWeight(ModelSQL, ModelView):
    'Journal Weight'
    __name__ = 'account.statement.journal.weight'

    journal = fields.Many2One('account.statement.journal', 'Journal',
        required=True, ondelete='CASCADE')
    type = fields.Selection([
            ('based-on-match', 'Based On Match'),
            ('combination-escape-threshold', 'Combination Escape Threshold'),
            ('date-match', 'Date Match'),
            ('escape-threshold', 'Escape Threshold'),
            ('max-suggestion-count', 'Max Suggestion Count'),
            ('move-line-max-count', 'Move Line Max Count'),
            ('combination-all-max-count', 'General Combination Max Count'),
            ('combination-line-penalty', 'Additional Line Penalty'),
            ('combination-party-penalty', 'Additional Party Penalty'),
            ('auto-use-margin', 'Automatic Application Minimum Margin'),
            ('number-match', 'Number Match'),
            ('origin-delta-days', 'Origin Delta Days'),
            ('origin-similarity', 'Origin Similarity'),
            ('origin-similarity-threshold', 'Origin Similarity Threshold'),
            ('party-match', 'Party Match'),
            ('party-uniformity', 'Party Uniformity'),
            ('target-combinations', 'Target Combinations'),
            ('type-combination-party', 'Type Combination Party'),
            ('type-combination-all', 'Type Combination All'),
            ('type-payment-group', 'Type Payment Group'),
            ('type-payment', 'Type Payment'),
            ('type-origin', 'Type Origin'),
            ('type-balance', 'Type Balance'),
            ('type-balance-invoice', 'Type Balance Invoice'),
            ('type-sale', 'Type Sale'),
            ('type-invoice', 'Type Invoice Reference'),
            ], 'Type', required=True)
    weight = fields.Integer('Weight', required=True, domain=[
            ('weight', '>=', 0),
            ])

    @classmethod
    def __setup__(cls):
        super().__setup__()
        cls._order.insert(0, ('type', 'ASC'))
        t = cls.__table__()
        cls._sql_constraints += [
            ('journal_weight_uniq', Unique(t, t.journal, t.type),
                'account_statement_common.msg_journal_weight_unique'),
            ]

    @fields.depends('type')
    def on_change_type(self):
        if not self.type:
            return
        self.weight = DEFAULT_WEIGHTS.get(self.type)

    @classmethod
    def create(cls, vlist):
        Journal = Pool().get('account.statement.journal')
        Journal._get_weight_cache.clear()
        return super().create(vlist)

    @classmethod
    def write(cls, *args):
        Journal = Pool().get('account.statement.journal')
        Journal._get_weight_cache.clear()
        super().write(*args)

    @classmethod
    def delete(cls, records):
        Journal = Pool().get('account.statement.journal')
        Journal._get_weight_cache.clear()
        return super().delete(records)

    def get_rec_name(self, name):
        parts = []
        if self.type:
            field = type(self).type
            parts.append(field.translated().__get__(self, type(self)))
        if self.journal:
            parts.append(self.journal.rec_name)
        return ' — '.join(parts) or super().get_rec_name(name)

    @classmethod
    def search_rec_name(cls, name, clause):
        return [('journal.rec_name', *clause[1:])]


class Journal(metaclass=PoolMeta):
    __name__ = 'account.statement.journal'

    statement_provider = fields.Selection([
        ('', 'Manual Import'),
        ], 'Synchronization Provider')

    account_statement_origin_sequence = fields.Many2One(
        'ir.sequence', "Account Statement Origin Sequence", required=True,
        domain=[
            ('sequence_type', '=',
                Id('account_statement_common',
                    'sequence_type_account_statement_origin')),
            ['OR',
                ('company', '=', Eval('company', -1)),
                ('company', '=', None),
            ]])
    one_move_per_origin = fields.Boolean("One Move per Origin",
        help="Check if want to create only one move per origin when post it "
        "even it has more than one line. Else it create one move for eaach "
        "line.")
    max_amount_tolerance = fields.Numeric('Max Amount tolerance',
        domain=[
            ('max_amount_tolerance', '>=', 0),
            ],
        help="In some cases, it is possible to have amounts that vary in X. "
        "This field if set is the maximum of the allowed tolerance. That is, "
        "if value is set when searching for similarities it will look for "
        "equal amounts or with +X, value that has been set here.")
    weights = fields.One2Many('account.statement.journal.weight', 'journal',
        'Weights')
    _get_weight_cache = Cache('account_statement_journal.get_weight')
    search_suggestions = fields.Boolean('Search Suggestions',
        help="Check if want to search automatically suggestions")
    apply_suggestions = fields.Boolean('Apply Suggestions Automatically',
        help="Apply an unambiguous exact-reference suggestion after searching. "
        "Otherwise, review and apply suggestions manually.")

    @classmethod
    def __setup__(cls):
        super().__setup__()
        cls._buttons.update({'evaluate_weights': {}})

    @classmethod
    def __register__(cls, module_name):
        table = cls.__table_handler__(module_name)
        migrate_provider = (not table.column_exist('statement_provider')
            and table.column_exist('enable_banking_session'))
        super().__register__(module_name)
        table = cls.__table_handler__(module_name)
        table.drop_column('acceptable_similarity')
        table.drop_column('similarity_threshold')
        if migrate_provider:
            journal = cls.__table__()
            cursor = Transaction().connection.cursor()
            cursor.execute(*journal.update([journal.statement_provider], ['']))
            cursor.execute(*journal.update([journal.statement_provider],
                ['enable_banking'], where=(journal.enable_banking_session != None)
                | (journal.synchronize_journal == True)))

    @staticmethod
    def default_validation():
        return 'balance'

    @staticmethod
    def default_one_move_per_origin():
        return False

    @staticmethod
    def default_max_amount_tolerance():
        return 0

    @staticmethod
    def default_search_suggestions():
        return True

    @staticmethod
    def default_apply_suggestions():
        return False

    def set_number(self, origins):
        'Fill the number field with the statement origin sequence.'
        StatementOrigin = Pool().get('account.statement.origin')
        for origin in origins:
            if origin.number:
                continue
            origin.number = self.account_statement_origin_sequence.get()
        StatementOrigin.save(origins)

    def get_weight(self, type):
        key = (self.id, type)
        weight = self._get_weight_cache.get(key)
        if weight is not None:
            return weight
        assert type in DEFAULT_WEIGHTS, "Type '%s' not valid" % type
        value = None
        for weight in self.weights:
            if weight.type == type:
                value = weight.weight
                break
        else:
            value = DEFAULT_WEIGHTS.get(type)
        self._get_weight_cache.set(key, value)
        return value

    def create_import_statement(self, date_from, date_to, review=False):
        "Create a registered statement for a connector's import interval."
        pool = Pool()
        Statement = pool.get('account.statement')
        Date = pool.get('ir.date')

        # Serialize imports from scheduled and interactive synchronization.
        self.__class__.lock([self])
        statement = Statement()
        statement.company = self.company
        statement.name = self.name
        statement.date = Date.today()
        statement.journal = self
        statement.banking_review = review
        if not review:
            statement.on_change_journal()
        statement.end_balance = Decimal(0)
        if self.validation == 'number_of_lines':
            statement.number_of_lines = 0
        if getattr(statement, 'start_balance', None) is None:
            statement.start_balance = Decimal(0)
        statement.start_date = datetime.combine(date_from, datetime.min.time())
        statement.end_date = datetime.combine(date_to, datetime.min.time())
        statement.save()
        Statement.register([statement])
        return statement

    def import_statement_transactions(self, statement, transactions,
            review=False):
        "Import normalized transactions, deduplicating within this journal."
        Origin = Pool().get('account.statement.origin')
        assert statement.journal == self
        origins = []
        for transaction in transactions:
            reference = transaction['entry_reference']
            if not reference and not review:
                continue
            origin = Origin()
            origin.statement = statement
            origin.company = self.company
            origin.currency = self.currency
            origin.state = 'registered'
            origin.number = None
            origin.entry_reference = reference
            origin.date = transaction['date']
            origin.amount = transaction['amount']
            origin.description = transaction.get('description')
            origin.balance = transaction.get('balance')
            origin.information = transaction.get('information', {})
            origins.append(origin)
        return self._review_downloaded_origins(origins,
            statement.start_date.date(), statement.end_date.date(),
            review=review)

    def _review_downloaded_origins(self, downloaded, date_from, date_to,
            review=True):
        Origin = Pool().get('account.statement.origin')
        existing = Origin.search([
                ('statement.journal', '=', self.id),
                ['OR',
                    [('date', '>=', date_from), ('date', '<=', date_to)],
                    ('entry_reference', 'in', list({
                            o.entry_reference for o in downloaded
                            if o.entry_reference})),
                    ],
                ])
        seen = set()
        created = []
        unmatched_new = set()
        for incoming in downloaded:
            candidates = []
            exact = []
            for origin in existing:
                differences = origin.review_differences(incoming)
                if not differences:
                    exact.append(origin)
                elif ((incoming.entry_reference
                            and incoming.entry_reference
                            == origin.entry_reference)
                        or differences == ['entry_reference']):
                    candidates.append((origin, differences))
            # Apply the Dict write/read conversions without inserting a
            # temporary origin on an already registered statement.
            if not exact and any(d == ['information'] for _, d in candidates):
                field = Origin._fields['information']
                values = {'id': incoming.id,
                    'information': field.sql_format(incoming.information)}
                incoming.information = field.get(
                    [incoming.id], Origin, 'information', [values])[incoming.id]
                previous, candidates = candidates, []
                for origin, differences in previous:
                    if 'information' in differences:
                        differences = origin.review_differences(incoming)
                    if differences:
                        candidates.append((origin, differences))
                    else:
                        exact.append(origin)
            if review:
                unmatched_new.difference_update(exact)
                unmatched_new.difference_update(o for o, differences in candidates
                    if 'amount' not in differences)
            if exact:
                seen.update(o.id for o in exact)
                seen.update(o.id for o, _ in candidates)
                for match in exact:
                    information = dict(match.information or {})
                    for key, value in (incoming.information or {}).items():
                        if key in {'booking_date', 'value_date'}:
                            if match.state == 'registered' and value:
                                information[key] = value
                        elif key not in {'transaction_date',
                                'remittance_information'}:
                            information.setdefault(key, value)
                    if information != (match.information or {}):
                        Origin.write([match], {'information': information})
                    for candidate, differences in candidates:
                        self._link_review_origins(match, candidate, differences)
                if review:
                    Origin.write([o for o in exact
                            if o.review_state == 'pending'],
                        {'review_state': 'reviewed'})
                continue
            incoming.review_state = (
                'discrepancy' if candidates
                else 'reviewed' if review else 'pending')
            incoming.review_created = bool(candidates)
            Origin.save([incoming])
            self.set_number([incoming])
            created.append(incoming)
            # A reused reference with a different amount does not explain
            # a missing payment of the same amount as the new arrival.
            if review and all('amount' in differences for _, differences
                    in candidates):
                unmatched_new.add(incoming)
            existing.append(incoming)
            seen.add(incoming.id)
            for origin, differences in candidates:
                seen.add(origin.id)
                self._link_review_origins(incoming, origin, differences)
        if review:
            missing = [o for o in existing if o.id not in seen
                and date_from <= o.date <= date_to and o.state != 'cancelled'
                and not (o.review_state == 'reviewed' and o.review_details)]
            linked = self._link_rebooked_origins(missing, unmatched_new)
            for origin in missing:
                if origin not in linked:
                    Origin.add_review_discrepancy(origin, gettext(
                            'account_statement_common.msg_review_missing'))
        return created

    def _link_rebooked_origins(self, missing, unmatched_new):
        "Link only unambiguous changes of bank reference and booking date."
        by_value_date = defaultdict(list)
        matches = defaultdict(list)
        counts = defaultdict(int)
        for origins in (unmatched_new, missing):
            for origin in origins:
                info = dict(origin.information or {})
                if not origin.entry_reference or not info.get('value_date'):
                    continue
                try:
                    booking = datetime.strptime(
                        info.pop('booking_date'), '%Y-%m-%d').date()
                except (KeyError, TypeError, ValueError):
                    continue
                key = (info['value_date'], origin.amount, origin.currency,
                    origin.description, origin.balance)
                if origins is unmatched_new:
                    by_value_date[key].append((origin, booking, info))
                    continue
                for new, new_booking, new_info in by_value_date.get(key, []):
                    if (0 < abs((new_booking - booking).days) <= 2
                            and origin.entry_reference != new.entry_reference
                            and info == new_info):
                        matches[origin].append(new)
                        counts[new] += 1
        linked = set()
        for origin, candidates in matches.items():
            if len(candidates) == 1 and counts[candidates[0]] == 1:
                new, = candidates
                self._link_review_origins(new, origin,
                    origin.review_differences(new))
                linked.add(origin)
        return linked

    def _link_review_origins(self, first, second, differences):
        Origin = Pool().get('account.statement.origin')
        # A known pair may already have been resolved manually.
        if second in first.review_origins and first in second.review_origins:
            return
        newer = max((first, second), key=lambda o: o.id)
        if newer.entry_reference and newer.statement.start_date:
            Origin.write([newer], {'review_created': True})
        labels = Origin.fields_get(differences)
        fields_changed = ', '.join(
            labels[name]['string'] for name in differences)
        if 'information' in differences:
            incoming = first.information or {}
            changes = []
            for key in second.review_information_differences(first):
                old = second.information[key]
                new = repr(incoming[key]) if key in incoming else '∅'
                changes.append(f'{key}: {old!r} → {new}')
            if changes:
                fields_changed += ' (' + '; '.join(changes) + ')'
        for target, related in ((first, second), (second, first)):
            Origin.add_review_discrepancy(target, gettext(
                    'account_statement_common.msg_review_difference',
                    origin=related.rec_name, fields=fields_changed), related)

    def finish_import_statement(self, statement, origins):
        "Finalize balances, number imported origins and queue suggestions."
        pool = Pool()
        Statement = pool.get('account.statement')
        Origin = pool.get('account.statement.origin')

        statement.end_balance = (
            statement.start_balance + sum(o.amount for o in origins))
        if origins:
            origins = sorted(origins, reverse=True)
            origins.sort(key=lambda o: o.date)
            self.set_number(origins)
        if self.validation == 'number_of_lines':
            statement.number_of_lines = len(list(statement.grouped_lines))
        statement.save()
        if origins:
            if self.search_suggestions:
                with Transaction().set_context(queue_name=QUEUE_NAME):
                    for origin in origins:
                        if origin.review_state == 'discrepancy':
                            continue
                        Origin.__queue__.search_suggestions([origin])
        else:
            with Transaction().set_context(_skip_warnings=True):
                Statement.validate_statement([statement])
                Statement.post([statement])

    @classmethod
    @ModelView.button
    def evaluate_weights(cls, journals):
        pool = Pool()
        Origin = pool.get('account.statement.origin')
        Payment = pool.get('account.payment')
        Invoice = pool.get('account.invoice')
        MoveLine = pool.get('account.move.line')

        def tuplify(line):
            x = line.related_to
            if (isinstance(x, Payment) and x.line
                    and isinstance(x.line.move_origin, Invoice)):
                x = x.move_origin
            elif isinstance(x, MoveLine) and isinstance(x.move_origin, Invoice):
                x = x.move_origin
            return (str(line.account), str(line.party), line.amount, str(x))

        reports = []
        for journal in journals:
            stats = defaultdict(list)
            origins = Origin.search([
                    ('statement.journal', '=', journal.id),
                    ('state', '=', 'posted'),
                    ], order=[
                    ('date', 'DESC'),
                    ('id', 'DESC'),
                    ], limit=100)
            for origin in origins:
                target = sorted([tuplify(x) for x in origin.lines])
                suggestions = []
                for suggestion in origin.suggested_lines_tree:
                    for child in suggestion.childs:
                        child.update_weight()
                    suggestion.update_weight()
                    suggestions.append(suggestion)
                suggestions = sorted(suggestions,
                    key=lambda x: (x.match_quality, x.weight),
                    reverse=True)
                position = -1
                for suggestion in suggestions:
                    position += 1
                    if suggestion.childs:
                        tuplified = sorted([tuplify(line) for line in
                                suggestion.childs])
                    else:
                        tuplified = [tuplify(suggestion)]
                    if tuplified != target:
                        continue
                    stats[position].append(origin)
                    break
                else:
                    stats[999].append(origin)

            report = (f'Journal {journal.name} ({journal.id}) stats on '
                f'{len(origins)}:\n\n')
            for position in sorted(stats):
                ids = ', '.join(str(x.id) for x in stats[position])
                report += f'  Position {position}: {len(stats[position])}\n'
                report += f'    Origins: {ids}\n'
            reports.append(report)
        raise UserError('\n\n'.join(reports))
