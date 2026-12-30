"""Pass 9 checks for the v31 byval span rules and installed declarations."""
from collections import defaultdict
from copy import deepcopy
import csv
from hashlib import sha256
import json
import unittest
from unittest.mock import patch

from asset_index import DEST
from metadata_extract import EXCLUDED, Metadata
from recover_declarations import byval_span_evidence
from test_dmm import fixture


class ByvalSpanTests(unittest.TestCase):
    def setUp(self):
        self.meta = Metadata(fixture())
        # Child's backing field (999) and setter parameter (902) lie between
        # the new Int32 and Byte anchors. All other fields have direct types.
        self.meta.byval.update({900: 0, 1000: 1})
        self.meta.params[1] = (*self.meta.params[1][:2], 902)
        self.evidence = defaultdict(lambda: defaultdict(set))

    def test_field_and_parameter_votes(self):
        result = byval_span_evidence(self.meta, self.evidence)
        self.assertIs(result, self.evidence)
        self.assertEqual(result, {
            999: {'System.Int32': {'byval field span'}},
            902: {'System.Int32': {'byval param span'}},
        })

    def test_corroborates_and_preserves_pass7_vote(self):
        self.evidence[999]['System.Int32'].add('property field')
        byval_span_evidence(self.meta, self.evidence, sorted(self.meta.byval),
                            require_corroboration=True)
        self.assertEqual(self.evidence[999], {'System.Int32': {'property field', 'byval field span'}})
        self.assertEqual(self.evidence[902], {'System.Int32': {'byval param span'}})

    def test_empty_known_is_a_noop(self):
        result = byval_span_evidence(self.meta, self.evidence, [], require_corroboration=True)
        self.assertIs(result, self.evidence)
        self.assertFalse(result)

    def test_excluded_declaring_type_or_ineligible_owner(self):
        for index, name in ((6, 'AppGuard.Child'), (0, 'GameGuard.Hidden'), (0, 'Type#900')):
            with self.subTest(index=index, name=name):
                names = self.meta.names.copy()
                names[index] = name
                with patch.object(self.meta, 'names', names):
                    byval_span_evidence(self.meta, self.evidence)
                self.assertFalse(self.evidence)

    def test_excluded_field_method_or_parameter(self):
        original = self.meta.string
        for record, remaining in ((self.meta.fields[1], 902), (self.meta.methods[1], 999),
                                  (self.meta.params[1], 999)):
            with self.subTest(name=original(record[0])):
                self.evidence.clear()
                with patch.object(self.meta, 'string',
                                  lambda key: 'AppGuard.Hidden' if key == record[0] else original(key)):
                    byval_span_evidence(self.meta, self.evidence)
                self.assertEqual(set(self.evidence), {remaining})

    def test_excluded_candidates_veto_all_new_votes(self):
        self.evidence[999]['AppGuard.Hidden'].add('property field')
        self.evidence[902]['GameGuard.Hidden'].add('parameter default')
        self.evidence[902]['System.Int32'].add('default type')
        before = deepcopy(self.evidence)
        byval_span_evidence(self.meta, self.evidence)
        self.assertEqual(self.evidence, before)

    def assert_rejected(self, message, **kwargs):
        before = deepcopy(self.evidence)
        with self.assertRaisesRegex(ValueError, message):
            byval_span_evidence(self.meta, self.evidence, **kwargs)
        self.assertEqual(self.evidence, before)

    def test_non_byval_return_even_on_excluded_type(self):
        self.meta.names[6] = 'AppGuard.Child'
        method = self.meta.methods[0]
        self.meta.methods[0] = (*method[:2], 901, *method[3:])
        self.assert_rejected('method return')

    def test_field_parameter_overlap_even_on_unused_parameter(self):
        self.meta.params[0] = (*self.meta.params[0][:2], 999)
        self.assert_rejected('Overlapping')

    def test_out_of_bounds_index(self):
        self.meta.params[1] = (*self.meta.params[1][:2], 1001)
        self.assert_rejected('beyond last byval')

    def test_missing_owner(self):
        self.meta.byval[900] = None
        self.assert_rejected('Missing')

    def test_generic_owner_container(self):
        owner = self.meta.types[0]
        self.meta.types[0] = (*owner[:6], 0, *owner[7:])
        self.assert_rejected('generic')

    def test_generic_owner_name(self):
        self.meta.names[0] = 'Generic`1'
        self.assert_rejected('generic')

    def test_disagreement_after_valid_vote(self):
        self.evidence[999]['System.Int32'].add('property field')
        self.evidence[902]['System.Byte'].add('parameter default')
        self.assert_rejected('disagrees')

    def test_disagreement_outside_member_spans(self):
        self.evidence[100]['System.Byte'].add('enum')
        self.assert_rejected('disagrees')

    def test_requires_independent_corroboration(self):
        self.evidence[99]['System.Int32'].add('enum')
        self.evidence[903][None].add('default type')
        self.evidence[904][''].add('default type')
        self.evidence[905]['AppGuard.Hidden'].add('default type')
        self.evidence[906]['System.Byte'].add('enum')
        self.evidence[906]['System.Int32'].add('property field')
        self.assert_rejected('No corroborating', require_corroboration=True)


@unittest.skipUnless((DEST / 'declarations.json').is_file(), 'Installed snapshot not present')
class InstalledSnapshotTests(unittest.TestCase):
    def test_counts_and_semantics_pin(self):
        stats = json.loads((DEST / 'declarations.json').read_text(encoding='utf-8'))
        self.assertEqual(stats['ambiguous_indices'], 0)
        self.assertEqual(stats['named_fields'], 41431)
        self.assertEqual(stats['fully_named_signatures'], 65392)
        # Of 10,833 potential indices, 26 occur only on fields of excluded types.
        self.assertEqual(stats['inferred_indices'], 10807)
        declarations = (DEST / 'declarations.txt').read_bytes()
        self.assertIsNone(EXCLUDED.search(declarations.decode('utf-8')))
        self.assertEqual(stats['declarations_sha256'], sha256(declarations).hexdigest())
        summary = json.loads((DEST / 'semantics_summary.json').read_text(encoding='utf-8'))
        self.assertEqual(summary['declarations_sha256'], stats['declarations_sha256'])

    def test_sources_and_prior_evidence(self):
        path = DEST / 'field_evidence.csv'
        self.assertIsNone(EXCLUDED.search(path.read_text(encoding='utf-8-sig')))
        spans = {'byval field span', 'byval param span'}
        sources = set()
        prior = []
        with path.open(encoding='utf-8-sig', newline='') as stream:
            for row in csv.DictReader(stream):
                votes = row['source'].split(', ')
                sources.update(votes)
                original = [vote for vote in votes if vote not in spans]
                if original:
                    prior.append(dict(row, source=', '.join(original)))
        self.assertLessEqual(spans | {
            'property field', 'ctor param field', 'method param field',
            'getter field', 'self field', 'closure delegate',
        }, sources)
        # Pin all pre-pass rows, including each candidate, acceptance and source.
        self.assertEqual(len(prior), 6842)
        self.assertEqual(sha256(json.dumps(prior, sort_keys=True).encode()).hexdigest(),
                         '9af4dae160c333341cfea8a08f0f6b0e343e7b8421ae9092dcc39d58979fbaf1')


if __name__ == '__main__':
    unittest.main()
