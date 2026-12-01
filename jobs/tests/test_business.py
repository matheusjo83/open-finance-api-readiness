"""The business rules over exported runs: nothing found on the clean transmitter, every business
defect found by the rule meant for it, and the contract layer's failures left out. The
comparison with the labels over a whole run is the report's (test_report.py)."""

import pytest

EXPECTED_RULE = {
    "inconsistent-balance": "balance.matches-transactions",
    "broken-pagination": "pagination.",
    "consent-not-enforced": "consent.enforced",
    "transaction-outside-window": "transactions.within-window",
    "broken-extension-history": "extensions.history-consistent",
    "extension-not-reflected": "consent.extension-reflected",
    "permission-rule-ignored": "consent.permission-groups",
    "wrong-permission-error": "consent.permission-groups",
    "permissions-not-trimmed": "consent.permissions-granted",
    "pending-resource-served": "accounts.listed",
    "multiple-approval-ignored": "consent.renewal-approvals",
}
RULES = {"balance.matches-transactions", "pagination.duplicate-item", "pagination.missing-next",
         "pagination.total-records", "consent.enforced", "transactions.within-window",
         "extensions.history-consistent", "consent.extension-reflected", "consent.permission-groups",
         "consent.permissions-granted", "accounts.listed", "consent.renewal-approvals",
         "payment.idempotent-repeat", "payment.idempotency-conflict", "payment.matches-consent",
         "payment.consent-authorised", "payment.consent-consumed", "payment.status-order",
         "payment.cancellation-allowed", "payment.settlement-reflected",
         "reporting.status-report-missing", "reporting.payment-type-mismatch", "reporting.final-status-mismatch",
         "reporting.reason-missing", "reporting.schd-missing", "reporting.status-report-late",
         "reporting.status-report-discarded", "reporting.invalid-reason-code"}
# The payment classes (decision 57), all in the run `payments`: the rule each one must fire.
PAYMENT_RULE = {
    "idempotency-ignored": "payment.idempotent-repeat",
    "idempotency-conflict-accepted": "payment.idempotency-conflict",
    "payment-diverges-accepted": "payment.matches-consent",
    "pending-approval-paid": "payment.consent-authorised",
    "consent-not-consumed": "payment.consent-consumed",
    "status-regression": "payment.status-order",
    "cancellation-wrongly-accepted": "payment.cancellation-allowed",
    "settlement-not-reflected": "payment.settlement-reflected",
}


def findings(run):
    return [c for c in run.checks if c["outcome"] == "finding"]


def test_clean_run_has_no_findings(runs):
    run = runs("clean")
    assert findings(run) == []
    assert {c["rule"] for c in run.checks} == RULES
    # Only the renewals of the companies with a single approval: nothing in the walk tells a
    # receiver that they have one, so a 201 there can be neither a pass nor a finding.
    inconclusive = [c for c in run.checks if c["outcome"] == "inconclusive"]
    assert {c["rule"] for c in inconclusive} == {"consent.renewal-approvals"}
    single = [c for c in run.checks if c["rule"] == "consent.renewal-approvals"]
    assert len(inconclusive) == len(single) == 1
    # Every rule was evaluated where it applies: balances, pages, accounts calls.
    by_rule = {}
    for c in run.checks:
        by_rule[c["rule"]] = by_rule.get(c["rule"], 0) + 1
    assert by_rule["balance.matches-transactions"] == run.tables["balances"].count() > 0
    assert by_rule["pagination.missing-next"] == run.tables["listing_pages"].count() > 0
    assert by_rule["consent.enforced"] > 0


def test_silver_tables(runs):
    run = runs("clean")
    assert run.tables["consent_reads"].where("consent_status != 'AUTHORISED'").count() >= 3
    items = run.tables["listing_items"]
    assert items.where("amount IS NULL AND operation != 'accountsGetAccounts'").count() == 0
    pages = run.tables["listing_pages"]
    assert pages.where("page > 1").count() > 0, "no multi-page listing in the walk"


@pytest.mark.parametrize("defect_id", list(EXPECTED_RULE))
def test_business_defects_are_found(defect_id, runs):
    run = runs(defect_id)
    injected = {i for i, label in run.label_of.items() if label["defect_class"] == defect_id}
    assert injected, f"{defect_id} never applied in the walk"
    flagged = {}
    for c in findings(run):
        flagged.setdefault(c["interaction_id"], set()).add(c["rule"])
    missed = injected - set(flagged)
    assert not missed, [run.label_of[i] for i in missed]
    assert set(flagged) <= injected, [i for i in flagged if i not in injected]
    for i in injected:
        assert any(rule.startswith(EXPECTED_RULE[defect_id]) for rule in flagged[i]), (run.label_of[i], flagged[i])


def test_pagination_variants_each_have_their_rule(runs):
    run = runs("broken-pagination")
    rule_of = {"duplicate-item": "pagination.duplicate-item", "missing-next": "pagination.missing-next",
               "wrong-total": "pagination.total-records"}
    by_interaction = {}
    for c in findings(run):
        by_interaction.setdefault(c["interaction_id"], set()).add(c["rule"])
    variants = set()
    for i, label in run.label_of.items():
        if label["defect_class"] == "broken-pagination":
            variants.add(label["defect_variant"])
            assert rule_of[label["defect_variant"]] in by_interaction.get(i, set()), label
    assert variants == set(rule_of)


def test_contract_failures_are_left_out(runs):
    run = runs("default")
    failed = {r["interaction_id"] for r in run.contract.where("verdict = 'fail'").collect()}
    assert failed
    assert not failed & {c["interaction_id"] for c in run.checks}


def test_missing_next_is_inconclusive_when_the_later_pages_were_left_out(runs):
    """A full page without a next link, whose later pages all failed the contract layer: the rule
    has no evidence either way (found in the reference campaign of 2026-11-19)."""
    from pyspark.sql import functions as F

    from rules import build

    run = runs("broken-pagination")
    target = next(i for i, label in run.label_of.items() if label["defect_variant"] == "missing-next")
    pages = run.tables["listing_pages"]
    page = pages.where(F.col("interaction_id") == target).first()
    later = [r["interaction_id"] for r in pages.where((F.col("listing") == page["listing"])
                                                      & (F.col("page") > page["page"])).collect()]
    assert later, "the walk probed no later page"
    contract = run.contract.withColumn(
        "verdict", F.when(F.col("interaction_id").isin(later), F.lit("fail")).otherwise(F.col("verdict")))
    checks = build(run.exchanges, contract)["business_checks"]
    outcome = checks.where((F.col("interaction_id") == target) & (F.col("rule") == "pagination.missing-next")).first()
    assert outcome["outcome"] == "inconclusive"
    # Unchanged, the same page is a finding.
    assert any(c["interaction_id"] == target and c["rule"] == "pagination.missing-next" for c in findings(run))


def test_consent_state_survives_one_failed_read(runs):
    """Each consent is read twice before use (decision 33): with one read failed by the contract
    layer the rule still decides from the other; with both failed it is inconclusive."""
    from pyspark.sql import functions as F

    from rules import build

    run = runs("consent-not-enforced")
    target = next(c for c in findings(run) if c["rule"] == "consent.enforced")
    call = run.exchanges.where(F.col("interaction_id") == target["interaction_id"]).first()
    reads = [r["interaction_id"] for r in run.exchanges.where(
        (F.col("walk_id") == call["walk_id"]) & (F.col("seq") < call["seq"])
        & (F.col("path") == f"/open-banking/consents/v3/consents/{call['consent']}")).collect()]
    assert len(reads) == 2, reads

    def outcome(failed):
        contract = run.contract.withColumn(
            "verdict", F.when(F.col("interaction_id").isin(failed), F.lit("fail")).otherwise(F.col("verdict")))
        checks = build(run.exchanges, contract)["business_checks"]
        return checks.where((F.col("interaction_id") == target["interaction_id"])
                            & (F.col("rule") == "consent.enforced")).first()["outcome"]

    assert outcome(reads[:1]) == outcome(reads[1:]) == "finding"
    assert outcome(reads) == "inconclusive"


def test_renewal_left_out_makes_the_extension_rules_inconclusive(runs):
    """When the last renewal's 201 failed the contract layer, the rules cannot know which
    expiration to expect: the read is inconclusive (the chain of the history is still judged)."""
    from pyspark.sql import functions as F

    from rules import RENEWAL, build

    run = runs("extension-not-reflected")
    target = next(c for c in findings(run) if c["rule"] == "consent.extension-reflected")
    read = run.exchanges.where(F.col("interaction_id") == target["interaction_id"]).first()
    consent = read["path"].rsplit("/", 1)[1]
    renewal = (run.exchanges.where((F.col("operation") == RENEWAL) & (F.col("status") == 201)
                                   & (F.col("walk_id") == read["walk_id"]) & (F.col("seq") < read["seq"])
                                   & F.col("path").contains(consent))
               .orderBy(F.col("seq").desc()).first())
    contract = run.contract.withColumn(
        "verdict", F.when(F.col("interaction_id") == renewal["interaction_id"], F.lit("fail")).otherwise(F.col("verdict")))
    checks = build(run.exchanges, contract)["business_checks"]
    outcome = checks.where((F.col("interaction_id") == target["interaction_id"])
                           & (F.col("rule") == "consent.extension-reflected")).first()["outcome"]
    assert outcome == "inconclusive"


BALANCES = ["ACCOUNTS_READ", "ACCOUNTS_BALANCES_READ", "RESOURCES_READ"]
CARDS = ["CREDIT_CARDS_ACCOUNTS_READ", "CREDIT_CARDS_ACCOUNTS_LIMITS_READ", "RESOURCES_READ"]
PF = ["CUSTOMERS_PERSONAL_IDENTIFICATIONS_READ", "RESOURCES_READ"]
PJ = ["CUSTOMERS_BUSINESS_IDENTIFICATIONS_READ", "RESOURCES_READ"]
INVESTMENTS = ["BANK_FIXED_INCOMES_READ", "CREDIT_FIXED_INCOMES_READ", "FUNDS_READ", "VARIABLE_INCOMES_READ",
               "TREASURE_TITLES_READ", "RESOURCES_READ"]


@pytest.mark.parametrize(("asked", "business", "codes", "grant"), [
    (BALANCES, False, [], BALANCES),
    (BALANCES + CARDS[:2], False, [], BALANCES),
    (INVESTMENTS, False, [], INVESTMENTS),
    (PJ + BALANCES[:2], True, [], PJ + BALANCES[:2]),
    (["ACCOUNTS_READ", "RESOURCES_READ"], False, ["COMBINACAO_PERMISSOES_INCORRETA"], None),
    (INVESTMENTS[1:], False, ["COMBINACAO_PERMISSOES_INCORRETA"], None),
    (PF + PJ[:1], True, ["PERMISSAO_PF_PJ_EM_CONJUNTO", "PERMISSOES_PJ_INCORRETAS"], None),
    (PJ, False, ["INFORMACOES_PJ_NAO_INFORMADAS"], None),
    (CARDS, False, ["SEM_PERMISSOES_FUNCIONAIS_RESTANTES"], None),
])
def test_our_reading_of_the_groups(spark, asked, business, codes, grant):
    """The job's own judge of a creation (rules.expected_creation), apart from the transmitter's."""
    from pyspark.sql import functions as F

    from rules import expected_creation

    df = spark.createDataFrame([(asked, business)], "asked array<string>, business boolean")
    expected_codes, expected_grant = expected_creation(F.col("asked"), F.col("business"))
    row = df.select(F.array_sort(expected_codes).alias("codes"), expected_grant.alias("grant")).first()
    assert row["codes"] == sorted(codes)
    if grant is not None:
        assert sorted(row["grant"]) == sorted(grant)


def test_balances_after_the_payments_are_checked_on_their_side(runs):
    """A settled Pix lowers the account during the walk (decision 55): the balances read after
    the payments are checked against a history read after them too, and pass; those before, against
    one read before."""
    from pyspark.sql import functions as F

    run = runs("clean")
    start = run.tables["exchanges"].where(F.col("path").startswith("/open-banking/payments/")).agg(F.min("seq")).first()[0]
    assert start is not None, "the walk made no payment"
    seq_of = {r["interaction_id"]: r["seq"] for r in run.tables["balances"].select("interaction_id", "seq").collect()}
    checks = [c for c in run.checks if c["rule"] == "balance.matches-transactions"]
    after = [c for c in checks if seq_of[c["interaction_id"]] >= start]
    assert len(after) >= 5 and all(c["outcome"] == "pass" for c in after)
    assert all(c["outcome"] == "pass" for c in checks)
    # The settled accounts' balances differ before and after: one history could not serve both.
    amounts = {}
    for r in run.tables["balances"].collect():
        amounts.setdefault(r["account_id"], set()).add(str(r["available_amount"]))
    assert sum(1 for values in amounts.values() if len(values) == 2) == 5


def test_payment_defects_are_found(runs):
    """Every payment class of the run, each exchange found by its rule, nothing else found."""
    run = runs("payments")
    flagged = {}
    for c in findings(run):
        flagged.setdefault(c["interaction_id"], set()).add(c["rule"])
    injected = {i: label for i, label in run.label_of.items() if label["defect_class"]}
    assert {label["defect_class"] for label in injected.values()} == set(PAYMENT_RULE)
    assert set(flagged) == set(injected), ([injected[i] for i in set(injected) - set(flagged)],
                                           [i for i in flagged if i not in injected])
    for i, label in injected.items():
        assert PAYMENT_RULE[label["defect_class"]] in flagged[i], (label, flagged[i])
    # Both sides of a hidden settlement: the history and the balance read after it.
    variants = {label["defect_variant"] for label in injected.values() if label["defect_class"] == "settlement-not-reflected"}
    assert variants == {"balance", "history"}
    # Both cancellations: the payment's and the consent's.
    variants = {label["defect_variant"] for label in injected.values()
                if label["defect_class"] == "cancellation-wrongly-accepted"}
    assert variants == {"payment", "consent"}


def _with_failed(run, interaction_ids):
    from pyspark.sql import functions as F

    from rules import build

    contract = run.contract.withColumn(
        "verdict", F.when(F.col("interaction_id").isin(interaction_ids), F.lit("fail")).otherwise(F.col("verdict")))
    return [r.asDict() for r in build(run.exchanges, contract)["business_checks"].collect()]


def test_a_message_the_contract_failed_is_still_evidence(runs):
    """The cancellation's 200 CANC failed by the contract layer (a bad signature, say) still tells
    that the payment was cancelled: the SCHD read after it is a regression all the same."""
    run = runs("payments")
    target = next(i for i, label in run.label_of.items() if label["defect_class"] == "status-regression")
    seq = next(c["seq"] for c in run.checks if c["interaction_id"] == target)
    cancel = run.exchanges.where(f"operation = 'paymentsPatchPixPaymentsPaymentId' AND status = 200 AND seq < {seq}").first()
    assert cancel is not None
    checks = _with_failed(run, [cancel["interaction_id"]])
    assert any(c["interaction_id"] == target and c["rule"] == "payment.status-order" and c["outcome"] == "finding"
               for c in checks)
    # The failed exchange itself is not judged.
    assert not any(c["interaction_id"] == cancel["interaction_id"] for c in checks)


def test_a_balance_without_its_reference_is_inconclusive(runs):
    """The balance read before the payments, left out by the contract layer: the balance read
    after the settlement has nothing to be compared with."""
    from pyspark.sql import functions as F

    run = runs("payments")
    target = next(i for i, label in run.label_of.items()
                  if label["defect_class"] == "settlement-not-reflected" and label["defect_variant"] == "balance")
    after = run.tables["balances"].where(F.col("interaction_id") == target).first()
    before = [r["interaction_id"] for r in run.tables["balances"].where(
        (F.col("account_id") == after["account_id"]) & (F.col("seq") < after["seq"])).collect()]
    assert before
    checks = _with_failed(run, before)
    outcome = next(c["outcome"] for c in checks if c["interaction_id"] == target and c["rule"] == "payment.settlement-reflected")
    assert outcome == "inconclusive"


# The payment status classes (decision 61), all in the run `payment-status`: the rule of each.
STATUS_CLASSES = ["status-report-missing", "payment-type-mismatch", "final-status-mismatch", "reason-missing",
                  "schd-missing", "status-report-late", "status-report-discarded", "invalid-reason-code"]


def test_status_defects_are_found(runs):
    """Every payment of the run is judged; each class's payments found by its rule and by no other,
    the clean payments by none."""
    run = runs("payment-status")
    payments = {i: label for i, label in run.label_of.items() if i.startswith("payment-status:")}
    assert {label["defect_class"] for label in payments.values()} == {*STATUS_CLASSES, None}
    flagged = {}
    for c in findings(run):
        flagged.setdefault(c["interaction_id"], set()).add(c["rule"])
    assert set(flagged) <= set(payments), "only the status reports' rules find anything in this run"
    for i, label in payments.items():
        expected = {f"reporting.{label['defect_class']}"} if label["defect_class"] else set()
        assert flagged.get(i, set()) == expected, (label, flagged.get(i))
    judged = {c["interaction_id"] for c in run.checks if c["rule"].startswith("reporting.")}
    assert judged == set(payments)


@pytest.mark.parametrize("name", ["clean", "payments", "inconsistent-balance"])
def test_no_status_findings_without_status_defects(runs, name):
    run = runs(name)
    status = [c for c in run.checks if c["rule"].startswith("reporting.")]
    assert status and not [c for c in status if c["outcome"] == "finding"]
    # Every payment the client reported is judged as missing or not, or as a scheduled one's SCHD.
    reported = {r["payment_id"] for r in run.tables["payment_status"].where("client_type IS NOT NULL").collect()}
    whole = {c["interaction_id"] for c in status
             if c["rule"] in ("reporting.status-report-missing", "reporting.schd-missing")}
    assert whole == {f"payment-status:{p}" for p in reported}


def test_the_properties_are_the_pinned_specs():
    """PROPERTIES is PaymentStatusRequest of specs/upstream/pcm.yml (read as text: no YAML here)."""
    from pathlib import Path

    from status_rules import PROPERTIES

    lines = (Path(__file__).resolve().parents[2] / "specs/upstream/pcm.yml").read_text().splitlines()
    start = lines.index("    PaymentStatusRequest:")
    names = []
    for line in lines[start + 3:]:
        if not line.startswith("        "):
            break
        if not line.startswith("         ") and line.rstrip().endswith(":"):
            names.append(line.strip()[:-1])
    assert names == PROPERTIES


def test_deadlines_discards_and_reasons(spark):
    """At the edges: the deadline is 08:00 in Brasília of the day after the event's day there; a
    report is discarded past 7 days before its sending or 5 minutes after it, and then not late."""
    from status_rules import STATUS_SCHEMA, judged_reports, status_reports

    def report(event, sent, status="ACSC", reason=None, **extra):
        body = {"eventDateTime": event, "consentId": "c", "clientOrgId": "o", "paymentId": f"p{len(rows)}",
                "paymentStatus": status, "paymentType": "IMMEDIATE", **extra}
        if reason is not None:
            body["statusReasonCode"] = reason
        rows.append(("r", sent, body))

    rows = []
    report("2026-11-17T02:30:00Z", "2026-11-17T10:59:59Z")   # 16th 23:30 in Brasília: on time
    report("2026-11-17T02:30:00Z", "2026-11-17T11:00:01Z")   # late
    report("2026-11-17T03:30:00Z", "2026-11-17T11:00:01Z")   # 17th 00:30 there: due on the 18th
    report("2026-11-10T12:00:00Z", "2026-11-17T12:00:00Z")   # 7 days exactly: kept, but late
    report("2026-11-10T11:59:59Z", "2026-11-17T12:00:00Z")   # older: discarded, so not late
    report("2026-11-17T12:05:00Z", "2026-11-17T12:00:00Z")   # 5 minutes ahead: kept
    report("2026-11-17T12:05:01Z", "2026-11-17T12:00:00Z")   # in the future
    report("2026-11-17T12:00:00Z", "2026-11-17T12:00:00Z", storageId="x")
    report("2026-11-17T12:00:00Z", "2026-11-17T12:00:00Z", "RJCT", "CANCELADO_PENDENCIA")
    report("2026-11-17T12:00:00Z", "2026-11-17T12:00:00Z", "RJCT", "")
    report("2026-11-17T12:00:00Z", "2026-11-17T12:00:00Z", "CANC", "CANCELADO_AGENDAMENTO")
    report("2026-11-17T12:00:00Z", "2026-11-17T12:00:00Z", "CANC")
    got = [(r["late"], r["discarded"], r["reason_missing"], r["reason_invalid"]) for r in judged_reports(
        status_reports(spark.createDataFrame(rows, STATUS_SCHEMA))).orderBy("payment_id").collect()]
    order = sorted(range(len(rows)), key=lambda i: f"p{i}")  # p10 sorts before p2
    expected = [(False, None, False, False), (True, None, False, False), (False, None, False, False),
                (True, None, False, False), (False, "older-than-7-days", False, False), (False, None, False, False),
                (False, "in-the-future", False, False), (False, "unknown-property", False, False),
                (False, None, False, True), (False, None, True, False), (False, None, False, False),
                (False, None, True, False)]
    assert got == [expected[i] for i in order]


def test_a_creation_the_contract_failed_leaves_its_payment_inconclusive(runs):
    """The paymentId the client reported came from a response the contract layer failed: it may
    be the broken field, so a payment with no status report cannot be called missing."""
    from pyspark.sql import functions as F

    from rules import build

    run = runs("payment-status")
    target = next(i for i, label in run.label_of.items() if label["defect_class"] == "status-report-missing")
    payment = target.split(":", 1)[1]
    creation = next(r["report"]["fapiInteractionId"] for r in run.client.collect()
                    if r["report"]["httpMethod"] == "POST" and any(
                        x["paymentId"] == payment for x in (r["report"]["additionalInfo"]["paymentList"] or [])))
    contract = run.contract.withColumn(
        "verdict", F.when(F.col("interaction_id") == creation, F.lit("fail")).otherwise(F.col("verdict")))
    checks = build(run.exchanges, contract, run.client, run.status)["business_checks"]
    outcome = checks.where((F.col("interaction_id") == target) & (F.col("rule") == "reporting.status-report-missing"))
    assert [r["outcome"] for r in outcome.collect()] == ["inconclusive"]
