"""The payment rules (item 21, stage 3; decision 57): what a receiver can tell of the Payments
API from the messages of its own walk (docs/business-rules.md#payments).

The evidence is every Payments exchange with a message (the signed payload the validator decoded,
or the body when it came as plain JSON), whatever the contract layer said of it: a message that
failed the signature rules still tells what the transmitter answered. Only the exchanges the
contract layer did not fail are judged.

- payment.idempotent-repeat: a payment sent again with the key and the `data` of one answered
  201 gets that payment again (201, the same paymentId).
- payment.idempotency-conflict: a key sent again with other `data` gets 422 ERRO_IDEMPOTENCIA.
- payment.matches-consent: a payment answered 201 has its consent's amount and creditor account
  (the consent as last served before it).
- payment.consent-authorised: a new payment (its key not sent before) answered 201 had its
  consent last read AUTHORISED.
- payment.consent-consumed: once a payment of an AUTHORISED consent is answered (201, or a 422
  but ERRO_IDEMPOTENCIA and CONSENTIMENTO_PENDENTE_AUTORIZACAO), the consent reads CONSUMED.
- payment.status-order: a payment is never read with a status before one already served
  (RCVD, then PDNG/ACCP/SCHD, then ACSC/RJCT/CANC, which are final).
- payment.cancellation-allowed: a cancellation is accepted only for a payment last served SCHD
  or PDNG and never final before (the consent's: for one of its payments at least).
- payment.settlement-reflected: after a payment is served ACSC, its debtor account (the accounts
  listing's branch and number) shows it: a history read after it, whole, has the PIX debit (the
  amount, the day, the creditor), and a balance read after it is the last balance read before
  the payments that agreed with its history, less the settled amounts. Every page of such a
  history is judged (the walk reads it in one page).
"""

from __future__ import annotations

from pyspark.sql import Column, DataFrame, Window
from pyspark.sql import functions as F
from pyspark.sql import types as T

PAYMENTS_PREFIX = "/open-banking/payments/"
CREATE = "paymentsPostPixPayments"
READ = "paymentsGetPixPaymentsPaymentId"
CANCEL = "paymentsPatchPixPaymentsPaymentId"
CONSENT_CANCEL = "paymentsPatchPixPaymentsConsentId"
CONSENT_CREATE = "paymentsPostConsents"
CONSENT_READ = "paymentsGetConsentsConsentId"
CONSENT_PAYMENTS = "paymentsGetConsentsConsentIdPayments"
PAYMENT_OPERATIONS = [CREATE, READ, CANCEL, CONSENT_PAYMENTS]
IDEMPOTENCY = "x-idempotency-key"
CONFLICT = "ERRO_IDEMPOTENCIA"
# The refusals that leave the consent as it was (the transmitter's 422s that do not consume it).
NOT_CONSUMING = [CONFLICT, "CONSENTIMENTO_PENDENTE_AUTORIZACAO"]
CANCELLABLE = ["SCHD", "PDNG"]
# The order of the statuses (portal "Máquina de Estados - v5.0.0"); 2 is final.
RANK = {"RCVD": 0, "PDNG": 1, "ACCP": 1, "SCHD": 1, "ACSC": 2, "RJCT": 2, "CANC": 2}
FINAL = 2
AMOUNT = T.DecimalType(20, 4)
TRANSACTIONS = "accountsGetAccountsAccountIdTransactions"
ACCOUNTS_LIST = "accountsGetAccounts"

S = T.StringType()
ITEMS = T.ArrayType(T.StructType([
    T.StructField("paymentId", S), T.StructField("consentId", S), T.StructField("status", S),
    T.StructField("statusUpdateDateTime", S),
    T.StructField("payment", T.StructType([T.StructField("amount", S)])),
    T.StructField("debtorAccount", T.StructType([T.StructField("issuer", S), T.StructField("number", S)])),
]))
CREDITOR_FIELDS = ["ispb", "issuer", "number", "accountType"]


def _check(df: DataFrame, rule: str, outcome: Column, pointer: Column, detail: Column) -> DataFrame:
    return df.select("run_id", "walk_id", "seq", "interaction_id", "operation", F.lit(rule).alias("rule"),
                     outcome.alias("outcome"), pointer.alias("pointer"), detail.alias("detail"))


def _when(finding: Column, inconclusive: Column | None = None) -> Column:
    outcome = F.when(finding, "finding").otherwise("pass")
    return outcome if inconclusive is None else F.when(inconclusive, "inconclusive").otherwise(outcome)


def _rank(status: Column) -> Column:
    return F.create_map(*[F.lit(x) for kv in RANK.items() for x in kv])[status]


def payment_exchanges(exchanges: DataFrame, contract: DataFrame) -> DataFrame:
    """The Payments exchanges with their message, its `data` as a list, the error code and
    whether the contract layer let them through (judged)."""
    verdicts = contract.select("run_id", "interaction_id", F.col("verdict").alias("contract_verdict"))
    body = F.col("response_body")
    message = F.coalesce(F.col("response_message"), F.when(F.ltrim(body).startswith("{"), body))
    data = F.get_json_object("message", "$.data")
    return (exchanges.where(F.col("path").startswith(PAYMENTS_PREFIX))
            .join(verdicts, ["run_id", "interaction_id"], "left")
            .withColumn("judged", F.coalesce(F.col("contract_verdict"), F.lit("pass")) != "fail")
            .withColumn("message", message)
            .withColumn("items_json", F.when(data.startswith("["), data).when(data.startswith("{"),
                                                                              F.concat(F.lit("["), data, F.lit("]"))))
            .withColumn("code", F.get_json_object("message", "$.errors[0].code")))


def served_payments(pay: DataFrame) -> DataFrame:
    """One row per payment served in a message (created, read, cancelled, listed)."""
    return (pay.where(F.col("operation").isin(PAYMENT_OPERATIONS) & F.col("items_json").isNotNull())
            .select("run_id", "walk_id", "seq", "interaction_id", "operation", "judged",
                    F.explode(F.from_json("items_json", ITEMS)).alias("item"))
            .where(F.col("item.paymentId").isNotNull())
            .select("run_id", "walk_id", "seq", "interaction_id", "operation", "judged",
                    F.col("item.paymentId").alias("payment_id"), F.col("item.consentId").alias("consent_id"),
                    F.col("item.status").alias("payment_status"),
                    F.substring("item.statusUpdateDateTime", 1, 10).alias("day"),
                    F.col("item.payment.amount").cast(AMOUNT).alias("amount"),
                    F.col("item.debtorAccount.issuer").alias("debtor_issuer"),
                    F.col("item.debtorAccount.number").alias("debtor_number")))


def consent_states(pay: DataFrame) -> DataFrame:
    """The payment consents as served (created or read): status, amount, creditor."""
    def get(path: str) -> Column:
        return F.get_json_object("message", f"$.data.{path}")
    return (pay.where(F.col("operation").isin(CONSENT_CREATE, CONSENT_READ) & F.col("status").isin(200, 201))
            .select("run_id", "walk_id", "seq", "interaction_id", "operation", "judged",
                    get("consentId").alias("consent_id"), get("status").alias("consent_status"),
                    get("payment.amount").cast(AMOUNT).alias("consent_amount"),
                    get("creditor.cpfCnpj").alias("creditor_document"),
                    *[get(f"payment.details.creditorAccount.{f}").alias(f"consent_{f}") for f in CREDITOR_FIELDS])
            .where(F.col("consent_id").isNotNull()))


def payment_requests(pay: DataFrame) -> DataFrame:
    """The POST /pix/payments: key, the request's `data`, amount and creditor, the answer."""
    def req(path: str) -> Column:
        return F.get_json_object("request_message", f"$.data[0].{path}")
    return (pay.where(F.col("operation") == CREATE)
            .select("run_id", "walk_id", "seq", "interaction_id", "operation", "judged", "status", "code", "consent",
                    F.col("request_headers")[IDEMPOTENCY].alias("key"),
                    F.get_json_object("request_message", "$.data").alias("request_data"),
                    req("payment.amount").cast(AMOUNT).alias("request_amount"),
                    *[req(f"creditorAccount.{f}").alias(f"request_{f}") for f in CREDITOR_FIELDS],
                    F.get_json_object("message", "$.data[0].paymentId").alias("payment_id")))


def _last_before(df: DataFrame, other: DataFrame, on: list[tuple[str, str]], prefix: str) -> DataFrame:
    """df joined with the latest row of `other` before it in the walk (columns prefixed)."""
    o = other.select(*[F.col(c).alias(f"{prefix}{c}") for c in other.columns])
    cond = (F.col("walk_id") == F.col(f"{prefix}walk_id")) & (F.col(f"{prefix}seq") < F.col("seq"))
    for left, right in on:
        cond = cond & (F.col(left) == F.col(f"{prefix}{right}"))
    rank = Window.partitionBy("interaction_id").orderBy(F.col(f"{prefix}seq").desc_nulls_last())
    return (df.join(o, cond, "left").withColumn("_rank", F.row_number().over(rank)).where("_rank = 1").drop("_rank"))


def request_checks(requests: DataFrame, consents: DataFrame) -> DataFrame:
    answered = (F.col("status") == 201) | ((F.col("status") == 422) & ~F.coalesce(F.col("code") == CONFLICT, F.lit(False)))
    # The first answered POST with the same key, earlier in the walk.
    first = requests.where(answered & F.col("key").isNotNull()).select(
        F.col("walk_id").alias("f_walk"), F.col("key").alias("f_key"), F.col("seq").alias("f_seq"),
        F.col("status").alias("f_status"), F.col("request_data").alias("f_data"), F.col("payment_id").alias("f_payment"))
    order = Window.partitionBy("interaction_id").orderBy("f_seq")
    keyed = (requests.where("judged").join(first, (F.col("walk_id") == F.col("f_walk")) & (F.col("key") == F.col("f_key"))
                                            & (F.col("f_seq") < F.col("seq")), "left")
             .withColumn("_rank", F.row_number().over(order)).where("_rank = 1").drop("_rank"))
    repeated = F.col("f_seq").isNotNull()

    repeats = keyed.where(repeated & F.col("request_data").eqNullSafe(F.col("f_data")) & (F.col("f_status") == 201))
    other = (F.col("status") != 201) | ~F.col("payment_id").eqNullSafe(F.col("f_payment"))
    repeat_checks = _check(repeats, "payment.idempotent-repeat", _when(other, F.col("f_payment").isNull()),
                           F.when(F.col("status") != 201, F.lit("status")).when(other, F.lit("/data/0/paymentId")),
                           F.when(other, F.format_string("%d %s for the key's payment %s", "status",
                                                         F.coalesce("payment_id", "code"), "f_payment")))

    conflicts = keyed.where(repeated & ~F.col("request_data").eqNullSafe(F.col("f_data")))
    accepted = ~((F.col("status") == 422) & F.coalesce(F.col("code") == CONFLICT, F.lit(False)))
    conflict_checks = _check(conflicts, "payment.idempotency-conflict", _when(accepted),
                             F.when(accepted, F.lit("status")),
                             F.when(accepted, F.format_string("%d %s for a key sent before with other data, not 422 %s",
                                                              "status", F.coalesce("payment_id", "code", F.lit("")),
                                                              F.lit(CONFLICT))))

    created = keyed.where(F.col("status") == 201)
    last = _last_before(created, consents, [("consent", "consent_id")], "c_")
    diverges = ~F.col("request_amount").eqNullSafe(F.col("c_consent_amount"))
    for f in CREDITOR_FIELDS:
        diverges = diverges | ~F.col(f"request_{f}").eqNullSafe(F.col(f"c_consent_{f}"))
    unknown = F.col("c_seq").isNull()
    match_checks = _check(last, "payment.matches-consent", _when(diverges & ~unknown, unknown),
                          F.when(diverges & ~unknown, F.lit("status")),
                          F.when(diverges & ~unknown, F.format_string(
                              "201 for %s to %s/%s, the consent is %s to %s/%s",
                              F.col("request_amount").cast("string"), "request_issuer", "request_number",
                              F.col("c_consent_amount").cast("string"), "c_consent_issuer", "c_consent_number")))

    new = last.where(~repeated)
    pending = F.col("c_consent_status") != "AUTHORISED"
    authorised_checks = _check(new, "payment.consent-authorised", _when(pending, unknown),
                               F.when(pending & ~unknown, F.lit("status")),
                               F.when(pending & ~unknown, F.format_string("201 for a consent last read %s",
                                                                          "c_consent_status")))
    return repeat_checks.unionByName(conflict_checks).unionByName(match_checks).unionByName(authorised_checks)


def consumed_checks(requests: DataFrame, consents: DataFrame) -> DataFrame:
    consuming = (F.col("status") == 201) | ((F.col("status") == 422) & ~F.coalesce(F.col("code").isin(NOT_CONSUMING), F.lit(False)))
    triggers = (_last_before(requests.where(consuming & F.col("consent").isNotNull()), consents,
                             [("consent", "consent_id")], "c_")
                .where(F.col("c_consent_status") == "AUTHORISED")
                .groupBy(F.col("walk_id").alias("t_walk"), F.col("consent").alias("t_consent"))
                .agg(F.min("seq").alias("t_seq")))
    reads = consents.where((F.col("operation") == CONSENT_READ) & F.col("judged"))
    after = reads.join(triggers, (F.col("walk_id") == F.col("t_walk")) & (F.col("consent_id") == F.col("t_consent"))
                       & (F.col("t_seq") < F.col("seq")))
    not_consumed = F.col("consent_status") != "CONSUMED"
    return _check(after, "payment.consent-consumed", _when(not_consumed), F.when(not_consumed, F.lit("/data/status")),
                  F.when(not_consumed, F.format_string("%s after a payment answered at seq %d", "consent_status", "t_seq")))


def status_checks(served: DataFrame) -> DataFrame:
    before = Window.partitionBy("walk_id", "payment_id").orderBy("seq").rowsBetween(Window.unboundedPreceding, -1)
    previous = Window.partitionBy("walk_id", "payment_id").orderBy("seq")
    ranked = (served.withColumn("rank", _rank(F.col("payment_status")))
              .withColumn("max_before", F.max("rank").over(before))
              .withColumn("last_before", F.lag("payment_status").over(previous))
              .withColumn("history", F.collect_list("payment_status").over(before)))
    reads = ranked.where((F.col("operation") == READ) & F.col("judged"))
    back = (F.col("rank") < F.col("max_before")) | ((_rank(F.col("last_before")) == FINAL)
                                                    & (F.col("payment_status") != F.col("last_before")))
    back = F.coalesce(back, F.lit(False))
    return _check(reads, "payment.status-order", _when(back), F.when(back, F.lit("/data/status")),
                  F.when(back, F.format_string("%s after %s", "payment_status", F.array_join("history", ","))))


def cancellation_checks(pay: DataFrame, served: DataFrame) -> DataFrame:
    # A payment is cancellable when last served SCHD or PDNG and never served final before: a
    # status read after a final one is not believed (payment.status-order finds it).
    so_far = Window.partitionBy("walk_id", "payment_id").orderBy("seq").rowsBetween(Window.unboundedPreceding, 0)
    last_status = (served.withColumn("final_seen", F.max(_rank(F.col("payment_status"))).over(so_far) == FINAL)
                   .withColumn("cancellable", F.col("payment_status").isin(CANCELLABLE) & ~F.col("final_seen"))
                   .select("walk_id", "seq", "payment_id", "consent_id", "payment_status", "cancellable"))
    payments = (pay.where((F.col("operation") == CANCEL) & F.col("judged"))
                .withColumn("payment_id", F.regexp_extract("path", r"/pix/payments/([^/]+)$", 1)))
    judged = _last_before(payments, last_status, [("payment_id", "payment_id")], "p_")
    allowed = F.coalesce(F.col("p_cancellable"), F.lit(False))
    unknown = F.col("p_seq").isNull()
    accepted = F.col("status") == 200
    payment_checks = _check(judged, "payment.cancellation-allowed", _when(accepted & ~allowed & ~unknown, unknown),
                            F.when(accepted & ~allowed & ~unknown, F.lit("status")),
                            F.when(accepted & ~allowed & ~unknown,
                                   F.format_string("cancelled (200) a payment last served %s", "p_payment_status")))

    consents = (pay.where((F.col("operation") == CONSENT_CANCEL) & F.col("judged"))
                .withColumn("consent_id", F.regexp_extract("path", r"/consents/([^/]+)/pix/payments$", 1)))
    s = last_status.select(*[F.col(c).alias(f"s_{c}") for c in last_status.columns])
    latest = Window.partitionBy("interaction_id", "s_payment_id").orderBy(F.col("s_seq").desc())
    of_consent = (consents.join(s, (F.col("walk_id") == F.col("s_walk_id")) & (F.col("consent_id") == F.col("s_consent_id"))
                                & (F.col("s_seq") < F.col("seq")), "left")
                  .withColumn("_rank", F.row_number().over(latest)).where("_rank = 1")
                  .groupBy("run_id", "walk_id", "seq", "interaction_id", "operation", "status")
                  .agg(F.count("s_payment_id").alias("known"),
                       F.sum(F.col("s_cancellable").cast("int")).alias("cancellable"),
                       F.array_join(F.collect_list("s_payment_status"), ",").alias("statuses")))
    none = F.coalesce(F.col("cancellable"), F.lit(0)) == 0
    bad = (F.col("status") == 202) & none & (F.col("known") > 0)
    consent_checks = _check(of_consent, "payment.cancellation-allowed", _when(bad, F.col("known") == 0),
                            F.when(bad, F.lit("status")),
                            F.when(bad, F.format_string("cancelled (202) a consent whose payments are %s", "statuses")))
    return payment_checks.unionByName(consent_checks)


def settlement_checks(served: DataFrame, consents: DataFrame, tables: dict[str, DataFrame], summary: DataFrame,
                      balance_checks: DataFrame) -> DataFrame:
    """payment.settlement-reflected, on the debtor account's histories and balances read after."""
    first = Window.partitionBy("walk_id", "payment_id").orderBy("seq")
    creditors = (consents.where(F.col("creditor_document").isNotNull())
                 .groupBy(F.col("walk_id").alias("cr_walk"), F.col("consent_id").alias("cr_consent"))
                 .agg(F.first("creditor_document").alias("creditor")))
    items = tables["listing_items"]
    accounts = (items.where(F.col("operation") == ACCOUNTS_LIST)
                .select(F.col("walk_id").alias("a_walk"), F.col("item_id").alias("account_id"),
                        F.col("branch_code").alias("a_branch"), F.col("account_number").alias("a_number")).distinct())
    settled = (served.where(F.col("payment_status") == "ACSC")
               .withColumn("_rank", F.row_number().over(first)).where("_rank = 1")
               .join(creditors, (F.col("walk_id") == F.col("cr_walk")) & (F.col("consent_id") == F.col("cr_consent")), "left")
               .join(accounts, (F.col("walk_id") == F.col("a_walk")) & (F.col("debtor_issuer") == F.col("a_branch"))
                     & (F.col("debtor_number") == F.col("a_number")))
               .select(F.col("walk_id").alias("st_walk"), "account_id", F.col("seq").alias("st_seq"),
                       F.col("payment_id").alias("st_payment"), F.col("amount").alias("st_amount"),
                       F.col("day").alias("st_day"), "creditor"))

    # The histories read after a settlement of their account, covering its day.
    pages = tables["listing_pages"].where(F.col("operation") == TRANSACTIONS)
    spans = (pages.groupBy("walk_id", "listing", "account_id")
             .agg(F.min("seq").alias("first_seq"), F.min("from_date").alias("from_date"), F.max("to_date").alias("to_date")))
    usable = (summary.where(F.col("complete") & (F.col("duplicated_ids") == 0))
              .join(tables["excluded_pages"].select("listing").distinct(), "listing", "left_anti")
              .select("listing", F.lit(True).alias("usable")))
    covered = (spans.join(settled, (F.col("walk_id") == F.col("st_walk")) & (spans["account_id"] == settled["account_id"])
                          & (F.col("st_seq") < F.col("first_seq"))
                          & (F.to_date("st_day") >= F.col("from_date")) & (F.to_date("st_day") <= F.col("to_date")))
               .drop(settled["account_id"]))
    debits = (items.where((F.col("operation") == TRANSACTIONS) & (F.col("tx_type") == "PIX")
                          & (F.col("credit_debit_type") == "DEBITO"))
              .select(F.col("listing").alias("d_listing"), F.col("item_id").alias("d_item"), F.col("amount").alias("d_amount"),
                      F.substring("transaction_date_time", 1, 10).alias("d_day"), F.col("partie").alias("d_partie")))
    found = (covered.join(debits, (F.col("listing") == F.col("d_listing")) & (F.col("d_amount") == F.col("st_amount"))
                          & (F.col("d_day") == F.col("st_day"))
                          & (F.col("creditor").isNull() | (F.col("d_partie") == F.col("creditor"))), "left")
             .groupBy("listing")
             .agg(F.countDistinct("st_payment").alias("settlements"), F.countDistinct("d_item").alias("debits"),
                  F.array_join(F.array_sort(F.collect_set("st_payment")), ",").alias("payments")))
    histories = (pages.join(found, "listing").join(usable, "listing", "left")
                 .withColumn("usable", F.coalesce("usable", F.lit(False))))
    missing = F.col("usable") & (F.col("debits") < F.col("settlements"))
    history_checks = _check(histories, "payment.settlement-reflected", _when(missing, ~F.col("usable")),
                            F.when(missing, F.lit("/data")),
                            F.when(missing, F.format_string("%d of the PIX debits of %s in the history read after",
                                                            "debits", "payments")))

    # The balances read after a settlement of their account: the last balance before the first
    # settlement that agreed with its history, less what was settled since.
    balances = tables["balances"]
    after = (balances.join(settled, (F.col("walk_id") == F.col("st_walk")) & (balances["account_id"] == settled["account_id"])
                           & (F.col("st_seq") < F.col("seq")))
             .drop(settled["account_id"]))
    agreed = (balances.join(balance_checks.where(F.col("outcome") == "pass").select("interaction_id"), "interaction_id")
              .select(F.col("walk_id").alias("b_walk"), F.col("account_id").alias("b_account"),
                      F.col("seq").alias("b_seq"), F.col("available_amount").alias("b_amount")))
    firsts = settled.groupBy("st_walk", F.col("account_id").alias("f_account")).agg(F.min("st_seq").alias("f_seq"))
    reference = (agreed.join(firsts, (F.col("b_walk") == F.col("st_walk")) & (F.col("b_account") == F.col("f_account"))
                             & (F.col("b_seq") < F.col("f_seq")))
                 .withColumn("_rank", F.row_number().over(Window.partitionBy("b_walk", "b_account").orderBy(F.col("b_seq").desc())))
                 .where("_rank = 1").select("b_walk", "b_account", "b_seq", "b_amount"))
    per_balance = (after.groupBy("run_id", "walk_id", "seq", "interaction_id", "operation", "account_id", "available_amount")
                   .agg(F.sum("st_amount").alias("settled_amount"),
                        F.array_join(F.array_sort(F.collect_set("st_payment")), ",").alias("payments"))
                   .join(reference, (F.col("walk_id") == F.col("b_walk")) & (F.col("account_id") == F.col("b_account")), "left")
                   .withColumn("expected", F.col("b_amount") - F.col("settled_amount")))
    differs = F.col("expected").isNotNull() & (F.col("available_amount") != F.col("expected"))
    balance_checks_ = _check(per_balance, "payment.settlement-reflected", _when(differs, F.col("expected").isNull()),
                             F.when(differs, F.lit("/data/availableAmount/amount")),
                             F.when(differs, F.format_string("availableAmount %s, %s before less %s settled (%s)",
                                                             F.col("available_amount").cast("string"),
                                                             F.col("b_amount").cast("string"),
                                                             F.col("settled_amount").cast("string"), "payments")))
    return history_checks.unionByName(balance_checks_)


def payment_rule_checks(tables: dict[str, DataFrame], summary: DataFrame, balance_checks: DataFrame) -> DataFrame:
    # Small (the Payments exchanges of one run) and read by every rule: cached, so the plans of
    # the rules start from them instead of the whole lineage (the planning took most of the time).
    pay = payment_exchanges(tables["exchanges"], tables["contract_results"]).cache()
    served = served_payments(pay).cache()
    consents = consent_states(pay).cache()
    requests = payment_requests(pay).cache()
    return (request_checks(requests, consents).unionByName(consumed_checks(requests, consents))
            .unionByName(status_checks(served)).unionByName(cancellation_checks(pay, served))
            .unionByName(settlement_checks(served, consents, tables, summary, balance_checks)))
