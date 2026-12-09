import unittest
from copy import deepcopy
from huaxia.evaluation import checkpoint_score, entity_score, partial
class EvaluationIntegrity(unittest.TestCase):
    def test_missing_field_does_not_equal_expected_null(self):
        ok,_=checkpoint_score({}, {'assertions':[{'path':'missing','op':'eq','value':None}]},{});self.assertFalse(ok)
    def test_empty_selection_cannot_pass_all_equal(self):
        ok,_=checkpoint_score({'amendment_results':[]},{'assertions':[{'path':'amendment_results','select_path':'applied_to_candidate','op':'all_equal','value':False}]},{});self.assertFalse(ok)
    def test_wrong_quote_cannot_satisfy_reference(self):
        out={'business_records':[{'quote_id':'q2','fields':{'amount_wan':100}}]}
        rule={'path':'business_records','where':{'quote_id':{'$ref':'q1'}},'select_path':'fields','op':'contains_object','value':{'amount_wan':100}}
        self.assertFalse(checkpoint_score(out,{'assertions':[rule]},{'q1':'q1'})[0])
    def test_binding_requires_unique_actual_object(self):
        out={'business_records':[{'quote_id':'q1'},{'quote_id':'q2'}]}
        cp={'assertions':[],'bindings':{'q':{'path':'business_records','select_path':'quote_id'}}};self.assertFalse(checkpoint_score(out,cp,{})[0])
    def test_unknown_assertion_cannot_silently_pass(self):
        self.assertFalse(checkpoint_score({'x':[]},{'assertions':[{'path':'x','op':'not-supported','value':[]}]},{})[0])
    def test_boolean_is_not_financial_number(self):
        self.assertFalse(partial({'amount_wan':True},{'amount_wan':1}))
    def test_entity_wrong_id_even_if_status_matches_fails(self):
        self.assertFalse(entity_score({'match_status':'matched','entity_id':'wrong'},{'match_status':'matched','entity_id':'right'})[0])
    def test_missing_candidate_recall_fails(self):
        self.assertFalse(entity_score({'candidates':[]},{'candidate_entity_ids':['a']})[0])
    def test_count_eq_counts_unique_selected_candidate_list(self):
        out={'entity_matches':[{'field':'our_account_raw','match_status':'ambiguous',
                                'candidates':[{'entity_id':'a'},{'entity_id':'b'}]}]}
        cp={'assertions':[{'path':'entity_matches','where':{'field':'our_account_raw'},
                           'select_path':'candidates','op':'count_eq','value':2}]}
        before=deepcopy((out,cp))
        ok,errors=checkpoint_score(out,cp,{})
        self.assertTrue(ok,errors)
        self.assertEqual((out,cp),before)
    def test_count_eq_counts_empty_list_in_one_selected_row_as_zero(self):
        out={'entity_matches':[{'field':'our_account_raw','candidates':[]}]}
        cp={'assertions':[{'path':'entity_matches','where':{'field':'our_account_raw'},
                           'select_path':'candidates','op':'count_eq','value':0}]}
        ok,errors=checkpoint_score(out,cp,{})
        self.assertTrue(ok,errors)
    def test_count_eq_without_select_path_still_counts_rows(self):
        out={'entity_matches':[{'field':'our_account_raw','candidates':[1,2]},
                               {'field':'counterparty_account_raw','candidates':[]}]}
        for rule in ({'path':'entity_matches','op':'count_eq','value':2},
                     {'path':'entity_matches','where':{'field':'our_account_raw'},'op':'count_eq','value':1},
                     {'path':'entity_matches','where':{'field':'missing'},'op':'count_eq','value':0}):
            with self.subTest(rule=rule):
                ok,errors=checkpoint_score(out,{'assertions':[rule]}, {})
                self.assertTrue(ok,errors)
    def test_count_eq_select_path_rejects_missing_row_even_for_zero(self):
        out={'entity_matches':[{'field':'other','candidates':[]}]}
        cp={'assertions':[{'path':'entity_matches','where':{'field':'our_account_raw'},
                           'select_path':'candidates','op':'count_eq','value':0}]}
        self.assertFalse(checkpoint_score(out,cp,{})[0])
    def test_count_eq_select_path_rejects_multiple_rows_instead_of_flattening(self):
        out={'entity_matches':[{'field':'our_account_raw','candidates':[{'entity_id':'a'}]},
                               {'field':'our_account_raw','candidates':[{'entity_id':'b'}]}]}
        cp={'assertions':[{'path':'entity_matches','where':{'field':'our_account_raw'},
                           'select_path':'candidates','op':'count_eq','value':2}]}
        self.assertFalse(checkpoint_score(out,cp,{})[0])
    def test_count_eq_select_path_rejects_non_list_field(self):
        for value in (None,'a',{'entity_id':'a'},1):
            with self.subTest(value=value):
                out={'entity_matches':[{'candidates':value}]}
                cp={'assertions':[{'path':'entity_matches','select_path':'candidates','op':'count_eq','value':1}]}
                self.assertFalse(checkpoint_score(out,cp,{})[0])
    def test_count_eq_selected_wrong_candidate_count_still_fails(self):
        out={'entity_matches':[{'candidates':[{'entity_id':'a'}]}]}
        cp={'assertions':[{'path':'entity_matches','select_path':'candidates','op':'count_eq','value':2}]}
        self.assertFalse(checkpoint_score(out,cp,{})[0])
    def test_count_eq_select_path_missing_field_does_not_mean_empty_list(self):
        out={'entity_matches':[{'field':'our_account_raw'}]}
        cp={'assertions':[{'path':'entity_matches','select_path':'candidates','op':'count_eq','value':0}]}
        self.assertFalse(checkpoint_score(out,cp,{})[0])
