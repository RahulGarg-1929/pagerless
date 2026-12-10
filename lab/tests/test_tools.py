from pagerless.tools import Investigation, pattern


def test_pattern_groups_numbers_and_ids():
    assert pattern("payment 2000123 failed after 35 ms") == pattern("payment 2000999 failed after 41 ms")


def test_results_get_sequential_ids(snapshot):
    inv = Investigation(snapshot)
    a = inv.call("get_alert")
    b = inv.call("error_summary")
    assert (a.id, b.id) == ("r1", "r2")
    assert "PaymentFailureRate" in a.text


def test_error_summary_counts_before_and_after(snapshot):
    text = Investigation(snapshot).call("error_summary").text
    assert '[ledger] ERROR "ledger posting failed: deadlock detected"' in text


def test_search_logs_filters_and_groups(snapshot):
    text = Investigation(snapshot).call("search_logs", {"query": "deadlock"}).text
    assert text.startswith("12 matching lines in 1 patterns")


def test_trace_tree_shows_failing_query(snapshot):
    text = Investigation(snapshot).call("failed_traces").text
    assert "ERROR deadlock detected" in text
    assert "[ledger] pg.query:UPDATE" in text


def test_deploys_are_relative_to_alert(snapshot):
    text = Investigation(snapshot).call("list_deploys").text
    assert "(alert-42s) [ledger] deploy v1.12.0" in text


def test_metric_query_and_unknown_metric(snapshot):
    inv = Investigation(snapshot)
    assert "result=deadlock" in inv.call("query_metric", {"name": "ledger_postings_per_s"}).text
    assert "No metric" in inv.call("query_metric", {"name": "nope"}).text


def test_service_map_can_be_hidden(snapshot):
    inv = Investigation(snapshot, use_service_map=False)
    assert "Unknown tool" in inv.call("service_map").text
    assert "service_map" not in inv.tool_names()


def test_bad_arguments_do_not_crash(snapshot):
    assert "Bad arguments" in Investigation(snapshot).call("get_alert", {"x": 1}).text
