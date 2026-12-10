from pagerless.evals import grade

RESULTS = {"r1": "[ledger] ERROR \"ledger posting failed: deadlock detected\": before=0 after=12", "r2": "latency is fine"}


def answer(component="ledger", category="deadlock", evidence=None):
    return {"root_causes": [{"component": component, "category": category}],
            "evidence": evidence if evidence is not None else [{"result": "r1", "quote": "ledger posting failed: deadlock detected"}]}


def test_right_answer_with_real_quote_closes(truth):
    g = grade(answer(), truth, RESULTS)
    assert g["correct"] and g["evidence_closure"] and g["evidence_verified"] == 1


def test_accepted_alternative_component(truth):
    assert grade(answer(component="postgres"), truth, RESULTS)["correct"]


def test_wrong_category_is_wrong(truth):
    assert not grade(answer(category="missing_index"), truth, RESULTS)["correct"]


def test_invented_quote_fails_closure(truth):
    g = grade(answer(evidence=[{"result": "r1", "quote": "deadlock detected in accounts table 47 times"}]), truth, RESULTS)
    assert g["correct"] and not g["evidence_closure"] and g["evidence_verified"] == 0


def test_quote_from_wrong_result_fails(truth):
    g = grade(answer(evidence=[{"result": "r2", "quote": "ledger posting failed: deadlock detected"}]), truth, RESULTS)
    assert not g["evidence_closure"]


def test_evidence_only_about_symptom_fails_closure(truth):
    g = grade(answer(evidence=[{"result": "r2", "quote": "latency is fine"}]), truth, RESULTS)
    assert g["evidence_verified"] == 1 and not g["evidence_closure"]


def test_two_faults_need_both(truth):
    two = {"faults": truth["faults"] + [{"fault": "clock_skew", "category": "clock_skew", "culprit": "gateway", "accepted_components": ["gateway"]}]}
    g = grade(answer(), two, RESULTS)
    assert not g["correct"] and g["matched"] == 1


def test_no_answer(truth):
    assert grade(None, truth, RESULTS) == {"correct": False, "matched": 0, "faults": 1, "evidence_items": 0, "evidence_verified": 0, "evidence_closure": False}


def test_masked_fault_is_optional(truth):
    masked = {"fault": "clock_skew", "category": "clock_skew", "culprit": "gateway", "accepted_components": ["gateway"]}
    # The deadlock is masked: the gateway rejected everything, so it left no trace.
    two = {"faults": [dict(truth["faults"][0], masked_by="clock_skew"), masked]}
    clock = {"root_causes": [{"component": "gateway", "category": "clock_skew"}],
             "evidence": [{"result": "r3", "quote": "rejected request: token expired"}]}
    g = grade(clock, two, {"r3": "[gateway] WARN \"rejected request: token expired\""})
    assert g["correct"] and g["evidence_closure"] and g["matched"] == 1
    # Naming both is also right, and missing the unmasked one is still wrong.
    both = dict(clock, root_causes=clock["root_causes"] + [{"component": "ledger", "category": "deadlock"}])
    assert grade(both, two, {})["matched"] == 2 and grade(both, two, {})["correct"]
    assert not grade(answer(), two, RESULTS)["correct"]
