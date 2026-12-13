from casegraph.storage.sqlite import claim_key


def test_claim_key_stable_across_reruns():
    kwargs = {
        "namespace": "casegraph",
        "version_id": "v1",
        "subject_norm": "organization:acme",
        "predicate": "ACQUIRED",
        "value_norm": "organization:beta-labs",
        "quote": "Acme acquired Beta Labs for $120 million",
    }
    assert claim_key(**kwargs) == claim_key(**kwargs)


def test_claim_key_changes_when_quote_changes():
    a = claim_key(
        namespace="casegraph",
        version_id="v1",
        subject_norm="organization:acme",
        predicate="ACQUIRED",
        value_norm="organization:beta-labs",
        quote="quote a",
    )
    b = claim_key(
        namespace="casegraph",
        version_id="v1",
        subject_norm="organization:acme",
        predicate="ACQUIRED",
        value_norm="organization:beta-labs",
        quote="quote b",
    )
    assert a != b
