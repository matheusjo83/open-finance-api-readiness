"""Business rules over one validation run (docs/business-rules.md).

Input: the validator's exchange log and contract results (JSONL), and for the payment status
rules (status_rules.py, decision 61) the client's PCM reports and the holder's payment status
reports. Output, as DataFrames:

- bronze: exchanges, contract_results (as read, typed), status_reports;
- silver: consent_reads, balances, listing_pages, listing_items, extension_items (parsed from
  the responses that passed the contract layer: verdict pass or warn), and renewals (the
  consent renewals that got a 201, with the date the walk asked for and whether the response
  passed the contract layer), payment_status (one row per payment, both sides);
- gold: business_checks, one row per rule evaluated on an exchange, with outcome pass, finding
  or inconclusive.

The payment rules (decision 57) are payment_rules.py's. The consent rules (decision 53) judge the consent creations by our own reading of the
permission groups (GROUPS below, from the portal's table; not the transmitter's code), the
accounts served against the consent's last list, and the business renewals against the run's
evidence of multiple approvers.

Pure DataFrame code: the job (job.py) does the reading and the Iceberg writes, the tests feed
exported runs from local files. Runs on the Spark image's Python 3.10.
"""

from __future__ import annotations

from pyspark.sql import Column, DataFrame, Window
from pyspark.sql import functions as F
from pyspark.sql import types as T

ACCOUNTS_LIST = "accountsGetAccounts"
BALANCES = "accountsGetAccountsAccountIdBalances"
TRANSACTIONS = "accountsGetAccountsAccountIdTransactions"
TRANSACTIONS_CURRENT = "accountsGetAccountsAccountIdTransactionsCurrent"
RENEWAL = "consentsPostConsentsConsentIdExtends"
CREATION = "consentsPostConsents"
EXTENSIONS = "consentsGetConsentsConsentIdExtensions"
# Only reads: the POST answers AWAITING_AUTHORISATION, and the authorisation happens outside the API.
CONSENT_READS = ["consentsGetConsentsConsentId"]
LISTINGS = [ACCOUNTS_LIST, TRANSACTIONS, TRANSACTIONS_CURRENT]
TRANSACTION_LISTINGS = [TRANSACTIONS, TRANSACTIONS_CURRENT]
# The specs' default page-size.
DEFAULT_PAGE_SIZE = 25
PAYMENTS_PREFIX = "/open-banking/payments/"
AMOUNT = T.DecimalType(20, 4)

# The permission groups (Consents 3.3.1; portal "Orientações - [DC] Consentimento", 219480491,
# version 31 of 2026-11-26): (category, chosen one by one, permissions without RESOURCES_READ).
RESOURCES_READ = "RESOURCES_READ"
GROUPS = [
    ("Cadastro", True, ["CUSTOMERS_PERSONAL_IDENTIFICATIONS_READ"]),
    ("Cadastro", True, ["CUSTOMERS_PERSONAL_ADITTIONALINFO_READ"]),
    ("Cadastro", True, ["CUSTOMERS_BUSINESS_IDENTIFICATIONS_READ"]),
    ("Cadastro", True, ["CUSTOMERS_BUSINESS_ADITTIONALINFO_READ"]),
    ("Contas", True, ["ACCOUNTS_READ", "ACCOUNTS_BALANCES_READ"]),
    ("Contas", True, ["ACCOUNTS_READ", "ACCOUNTS_OVERDRAFT_LIMITS_READ"]),
    ("Contas", True, ["ACCOUNTS_READ", "ACCOUNTS_TRANSACTIONS_READ"]),
    ("Cartão de Crédito", True, ["CREDIT_CARDS_ACCOUNTS_READ", "CREDIT_CARDS_ACCOUNTS_LIMITS_READ"]),
    ("Cartão de Crédito", True, ["CREDIT_CARDS_ACCOUNTS_READ", "CREDIT_CARDS_ACCOUNTS_TRANSACTIONS_READ"]),
    ("Cartão de Crédito", True, ["CREDIT_CARDS_ACCOUNTS_READ", "CREDIT_CARDS_ACCOUNTS_BILLS_READ",
                                 "CREDIT_CARDS_ACCOUNTS_BILLS_TRANSACTIONS_READ"]),
    ("Operações de Crédito", False, [
        f"{product}_{suffix}" for product in ("LOANS", "FINANCINGS", "UNARRANGED_ACCOUNTS_OVERDRAFT", "INVOICE_FINANCINGS")
        for suffix in ("READ", "WARRANTIES_READ", "SCHEDULED_INSTALMENTS_READ", "PAYMENTS_READ")]),
    ("Investimento", False, ["BANK_FIXED_INCOMES_READ", "CREDIT_FIXED_INCOMES_READ", "FUNDS_READ",
                             "VARIABLE_INCOMES_READ", "TREASURE_TITLES_READ"]),
    ("Câmbio", False, ["EXCHANGES_READ"]),
]
# What the synthetic transmitter offers among the products chosen one by one (decision 53).
OFFERED = {"Cadastro", "Contas"}
PERSONAL = ["CUSTOMERS_PERSONAL_IDENTIFICATIONS_READ", "CUSTOMERS_PERSONAL_ADITTIONALINFO_READ"]
BUSINESS_REGISTRATION = ["CUSTOMERS_BUSINESS_IDENTIFICATIONS_READ", "CUSTOMERS_BUSINESS_ADITTIONALINFO_READ"]
GROUP_CODES = ["PERMISSAO_PF_PJ_EM_CONJUNTO", "INFORMACOES_PJ_NAO_INFORMADAS", "PERMISSOES_PJ_INCORRETAS",
               "COMBINACAO_PERMISSOES_INCORRETA", "SEM_PERMISSOES_FUNCIONAIS_RESTANTES"]
PENDING = "STATUS_RESOURCE_PENDING_AUTHORISATION"

S = T.StringType()
EXCHANGE_SCHEMA = T.StructType([
    T.StructField("run_id", S), T.StructField("walk_id", S), T.StructField("seq", T.LongType()),
    T.StructField("ts", S), T.StructField("interaction_id", S), T.StructField("method", S),
    T.StructField("path", S), T.StructField("query", S), T.StructField("operation", S),
    T.StructField("consent", S), T.StructField("request_headers", T.MapType(S, S)),
    T.StructField("request_body", S), T.StructField("status", T.IntegerType()),
    T.StructField("response_headers", T.MapType(S, S)), T.StructField("response_body", S),
    # The Payments API's signed messages, decoded (unchecked) by the validator.
    T.StructField("request_message", S), T.StructField("response_message", S),
    # The institution (decision 66); null in the runs of v3.
    T.StructField("server_org_id", S),
])
FINDING = T.StructType([T.StructField(n, S) for n in ("rule", "severity", "pointer", "message")])
CONTRACT_SCHEMA = T.StructType([
    T.StructField("run_id", S), T.StructField("walk_id", S), T.StructField("seq", T.LongType()),
    T.StructField("ts", S), T.StructField("interaction_id", S), T.StructField("method", S),
    T.StructField("path", S), T.StructField("query", S), T.StructField("api", S),
    T.StructField("operation", S), T.StructField("status", T.IntegerType()), T.StructField("verdict", S),
    T.StructField("rules", T.ArrayType(S)), T.StructField("findings", T.ArrayType(FINDING)),
    T.StructField("server_org_id", S),
])
CHECK_COLUMNS = ["run_id", "walk_id", "seq", "interaction_id", "operation", "rule", "outcome", "pointer", "detail"]

# What the rules read from the response bodies (from_json leaves the rest out).
CONSENT_BODY = T.StructType([T.StructField("data", T.StructType([
    T.StructField("consentId", S), T.StructField("status", S), T.StructField("expirationDateTime", S)]))])
BALANCE_BODY = T.StructType([T.StructField("data", T.StructType([
    T.StructField("availableAmount", T.StructType([T.StructField("amount", S)]))]))])
EXTENSIONS_BODY = T.StructType([T.StructField("data", T.ArrayType(T.StructType([
    T.StructField("expirationDateTime", S), T.StructField("previousExpirationDateTime", S),
    T.StructField("requestDateTime", S)])))])
CREATION_BODY = T.StructType([
    T.StructField("data", T.StructType([T.StructField("permissions", T.ArrayType(S))])),
    T.StructField("errors", T.ArrayType(T.StructType([T.StructField("code", S)])))])
LISTING_BODY = T.StructType([
    T.StructField("data", T.ArrayType(T.StructType([
        T.StructField("accountId", S), T.StructField("transactionId", S),
        T.StructField("creditDebitType", S), T.StructField("completedAuthorisedPaymentType", S),
        T.StructField("transactionAmount", T.StructType([T.StructField("amount", S)])),
        T.StructField("transactionDateTime", S), T.StructField("type", S), T.StructField("partieCnpjCpf", S),
        T.StructField("branchCode", S), T.StructField("number", S), T.StructField("checkDigit", S),
    ]))),
    T.StructField("links", T.StructType([T.StructField("next", S)])),
    T.StructField("meta", T.StructType([T.StructField("totalRecords", T.LongType()),
                                        T.StructField("totalPages", T.LongType())])),
])


def _param(name: str) -> Column:
    return F.nullif(F.regexp_extract(F.coalesce(F.col("query"), F.lit("")), rf"(?:^|&){name}=([^&]*)", 1), F.lit(""))


def _consent_of_path() -> Column:
    return F.nullif(F.regexp_extract("path", r"/consents/v\d+/consents/([^/]+)/", 1), F.lit(""))


def _account_id() -> Column:
    return F.nullif(F.regexp_extract("path", r"/accounts/v\d+/accounts/([^/]+)", 1), F.lit(""))


def _listing() -> Column:
    """The listing an exchange belongs to: walk, consent, path, page size and the query apart
    from page."""
    rest = F.regexp_replace(F.regexp_replace(F.coalesce(F.col("query"), F.lit("")), r"(^|&)(page|page-size)=[^&]*", ""), r"^&", "")
    return F.concat_ws("|", "walk_id", F.coalesce("consent", F.lit("")), "path", rest, _page_size().cast("string"))


def _page_size() -> Column:
    return F.coalesce(_param("page-size").cast("long"), F.lit(DEFAULT_PAGE_SIZE))


def _page() -> Column:
    return F.coalesce(_param("page").cast("long"), F.lit(1))


def bronze(exchanges: DataFrame, contract: DataFrame) -> dict[str, DataFrame]:
    return {
        "exchanges": exchanges.withColumn("ts", F.to_timestamp("ts")),
        "contract_results": contract.withColumn("ts", F.to_timestamp("ts")),
    }


def usable(exchanges: DataFrame, contract: DataFrame) -> DataFrame:
    """The 2xx exchanges the contract layer did not fail (the business layer's input)."""
    verdicts = contract.select("run_id", "interaction_id", F.col("verdict").alias("contract_verdict"))
    return (exchanges.join(verdicts, ["run_id", "interaction_id"], "left")
            .where((F.col("contract_verdict") != "fail") & F.col("status").between(200, 299)))


def silver(ok: DataFrame) -> dict[str, DataFrame]:
    keys = ["run_id", "walk_id", "seq", "interaction_id", "ts", "operation", "consent"]

    consents = (ok.where(F.col("operation").isin(CONSENT_READS))
                .withColumn("body", F.from_json("response_body", CONSENT_BODY))
                .select(*keys, F.col("body.data.consentId").alias("consent_id"),
                        F.col("body.data.status").alias("consent_status"),
                        F.to_timestamp("body.data.expirationDateTime").alias("expiration_ts"))
                .where(F.col("consent_id").isNotNull()))

    balances = (ok.where(F.col("operation") == BALANCES)
                .withColumn("body", F.from_json("response_body", BALANCE_BODY))
                .select(*keys, _account_id().alias("account_id"),
                        F.col("body.data.availableAmount.amount").cast(AMOUNT).alias("available_amount")))

    # A listing: the pages of one request across page numbers (same walk, consent, path, page
    # size and the other query parameters).
    pages = (ok.where(F.col("operation").isin(LISTINGS))
             .withColumn("body", F.from_json("response_body", LISTING_BODY))
             .select(*keys, _account_id().alias("account_id"), _listing().alias("listing"),
                     _page().alias("page"), _page_size().alias("page_size"),
                     F.to_date(_param("fromBookingDate")).alias("from_date"),
                     F.to_date(_param("toBookingDate")).alias("to_date"),
                     F.col("body.links.next").isNotNull().alias("has_next"),
                     F.col("body.meta.totalRecords").alias("total_records"),
                     F.col("body.meta.totalPages").alias("total_pages"),
                     F.coalesce(F.size("body.data"), F.lit(0)).alias("item_count"),
                     F.col("body.data").alias("data")))
    items = (pages.select("run_id", "walk_id", "interaction_id", "operation", "consent", "listing", "account_id", "page",
                          F.posexplode("data").alias("item_index", "item"))
             .select("run_id", "walk_id", "interaction_id", "operation", "consent", "listing", "account_id", "page",
                     "item_index",
                     F.coalesce("item.transactionId", "item.accountId").alias("item_id"),
                     F.col("item.creditDebitType").alias("credit_debit_type"),
                     F.col("item.completedAuthorisedPaymentType").alias("payment_type"),
                     F.col("item.transactionAmount.amount").cast(AMOUNT).alias("amount"),
                     F.col("item.transactionDateTime").alias("transaction_date_time"),
                     # What the payment rules need: a transaction's type and counterpart, an
                     # account's branch and number (as a payment's debtorAccount writes them).
                     F.col("item.type").alias("tx_type"), F.col("item.partieCnpjCpf").alias("partie"),
                     F.col("item.branchCode").alias("branch_code"),
                     F.concat(F.col("item.number"), F.coalesce(F.col("item.checkDigit"), F.lit(""))).alias("account_number")))
    histories = (ok.where(F.col("operation") == EXTENSIONS)
                 .withColumn("body", F.from_json("response_body", EXTENSIONS_BODY))
                 .select(*keys, _consent_of_path().alias("consent_id"), F.posexplode("body.data").alias("item_index", "item"))
                 .select(*keys, "consent_id", "item_index",
                         F.to_timestamp("item.expirationDateTime").alias("expiration_ts"),
                         F.to_timestamp("item.previousExpirationDateTime").alias("previous_ts"),
                         F.to_timestamp("item.requestDateTime").alias("request_ts")))
    return {"consent_reads": consents, "balances": balances, "listing_pages": pages.drop("data"), "listing_items": items,
            "extension_items": histories}


def renewals(exchanges: DataFrame, ok: DataFrame) -> DataFrame:
    """The renewals that got a 201: the expiration the walk asked for (its own request body), and
    whether the response passed the contract layer. A 201 the contract layer failed may or may
    not have taken effect, so what follows it is inconclusive."""
    usable_ids = ok.select("interaction_id", F.lit(True).alias("usable"))
    return (exchanges.where((F.col("operation") == RENEWAL) & (F.col("status") == 201))
            .select("run_id", "walk_id", "seq", "interaction_id", _consent_of_path().alias("consent_id"),
                    F.to_timestamp(F.get_json_object("request_body", "$.data.expirationDateTime")).alias("requested_ts"))
            .join(usable_ids, "interaction_id", "left").withColumn("usable", F.coalesce("usable", F.lit(False))))


def _last_renewal(df: DataFrame, renewals_df: DataFrame, key: str) -> DataFrame:
    """df joined with the last 201 renewal of the same consent, earlier in the walk (if any)."""
    r = renewals_df.select(F.col("walk_id").alias("r_walk"), F.col("consent_id").alias("r_consent"),
                           F.col("seq").alias("r_seq"), "requested_ts", F.col("usable").alias("renewal_usable"))
    joined = df.join(r, (df["walk_id"] == r["r_walk"]) & (df["consent_id"] == r["r_consent"]) & (r["r_seq"] < df["seq"]), "left")
    last = Window.partitionBy(key).orderBy(F.col("r_seq").desc_nulls_last())
    return joined.withColumn("rank", F.row_number().over(last)).where("rank = 1").drop("rank", "r_walk", "r_consent")


def _check(df: DataFrame, rule: str, outcome: Column, pointer: Column, detail: Column) -> DataFrame:
    return df.select("run_id", "walk_id", "seq", "interaction_id", "operation", F.lit(rule).alias("rule"),
                     outcome.alias("outcome"), pointer.alias("pointer"), detail.alias("detail"))


def _when(finding: Column, inconclusive: Column | None = None) -> Column:
    outcome = F.when(finding, "finding").otherwise("pass")
    return outcome if inconclusive is None else F.when(inconclusive, "inconclusive").otherwise(outcome)


def listings(pages: DataFrame, items: DataFrame) -> DataFrame:
    """Per listing: complete (pages 1..n, the last without a next link), item count, duplicates."""
    last = Window.partitionBy("listing").orderBy(F.col("page").desc())
    summary = (pages.withColumn("is_last", F.row_number().over(last) == 1)
               .groupBy("run_id", "listing")
               .agg(F.min("page").alias("first_page"), F.max("page").alias("last_page"),
                    F.countDistinct("page").alias("pages"), F.sum("item_count").alias("items"),
                    F.max(F.when(F.col("is_last"), F.col("has_next"))).alias("last_has_next")))
    dupes = (items.groupBy("listing", "item_id").count().where("count > 1")
             .groupBy("listing").agg(F.count("*").alias("duplicated_ids")))
    return (summary.join(dupes, "listing", "left").fillna({"duplicated_ids": 0})
            .withColumn("complete", (F.col("first_page") == 1) & (F.col("pages") == F.col("last_page"))
                        & ~F.col("last_has_next")))


def gold(silver_tables: dict[str, DataFrame]) -> DataFrame:
    pages, items = silver_tables["listing_pages"], silver_tables["listing_items"]
    summary = listings(pages, items)

    # transactions.within-window: every transaction dated inside the requested booking window.
    tx_pages = pages.where(F.col("operation").isin(TRANSACTION_LISTINGS))
    outside = (items.where(F.col("operation").isin(TRANSACTION_LISTINGS))
               .join(tx_pages.select("interaction_id", "from_date", "to_date"), "interaction_id")
               .withColumn("day", F.to_date(F.substring("transaction_date_time", 1, 10)))
               .where((F.col("day") < F.col("from_date")) | (F.col("day") > F.col("to_date")))
               .groupBy("interaction_id")
               .agg(F.min("item_index").alias("first_outside"), F.count("*").alias("outside"),
                    F.min("transaction_date_time").alias("example")))
    window = tx_pages.join(outside, "interaction_id", "left")
    window_checks = _check(
        window, "transactions.within-window",
        _when(F.col("outside").isNotNull(), F.col("from_date").isNull() | F.col("to_date").isNull()),
        F.when(F.col("outside").isNotNull(), F.format_string("/data/%d/transactionDateTime", "first_outside")),
        F.when(F.col("outside").isNotNull(), F.format_string("%d transaction(s) outside %s..%s, e.g. %s", "outside",
                                                              F.col("from_date").cast("string"),
                                                              F.col("to_date").cast("string"), "example")))

    # pagination.duplicate-item: an item id already seen earlier in the listing.
    order = Window.partitionBy("listing", "item_id").orderBy("page", "item_index")
    repeated = (items.withColumn("occurrence", F.row_number().over(order)).where("occurrence > 1")
                .groupBy("interaction_id").agg(F.min("item_index").alias("first_repeat"),
                                               F.first("item_id").alias("repeated_id")))
    dup = pages.join(repeated, "interaction_id", "left")
    dup_checks = _check(dup, "pagination.duplicate-item", _when(F.col("first_repeat").isNotNull()),
                        F.when(F.col("first_repeat").isNotNull(), F.format_string("/data/%d", "first_repeat")),
                        F.when(F.col("first_repeat").isNotNull(), F.concat(F.lit("repeats "), "repeated_id")))

    # pagination.missing-next: no next link although a later page exists (totalPages, or a later
    # page of the listing with items, which the walk probes for). When the only later page was
    # left out by the contract layer, a full page without a next link cannot be judged.
    later = (pages.where("item_count > 0").select("listing", F.col("page").alias("later_page")))
    has_later = (pages.join(later, "listing").where(F.col("later_page") > F.col("page"))
                 .groupBy("interaction_id").agg(F.min("later_page").alias("later_page")))
    excluded = silver_tables["excluded_pages"].select("listing", F.col("page").alias("excluded_page"))
    has_excluded = (pages.join(excluded, "listing").where(F.col("excluded_page") > F.col("page"))
                    .groupBy("interaction_id").agg(F.min("excluded_page").alias("excluded_page")))
    nxt = pages.join(has_later, "interaction_id", "left").join(has_excluded, "interaction_id", "left")
    missing = ~F.col("has_next") & (F.col("later_page").isNotNull()
                                    | (F.col("total_pages").isNotNull() & (F.col("page") < F.col("total_pages"))))
    undecided = (~F.col("has_next") & (F.col("item_count") >= F.col("page_size"))
                 & F.col("excluded_page").isNotNull())
    next_checks = _check(nxt, "pagination.missing-next", _when(missing, ~missing & undecided),
                         F.when(missing, F.lit("/links/next")),
                         F.when(missing, F.format_string("page %d of the listing has no next link", "page")))

    # pagination.total-records: meta.totalRecords equals the items of the complete listing.
    totals = (pages.where(F.col("total_records").isNotNull())
              .join(summary.select("listing", "complete", "items"), "listing"))
    wrong_total = F.col("total_records") != F.col("items")
    total_checks = _check(totals, "pagination.total-records", _when(wrong_total, ~F.col("complete")),
                          F.when(F.col("complete") & wrong_total, F.lit("/meta/totalRecords")),
                          F.when(F.col("complete") & wrong_total,
                                 F.format_string("totalRecords %d, listing has %d", "total_records", "items")))

    # balance.matches-transactions: availableAmount equals the signed sum of the completed
    # transactions, over a complete transaction history of the account without repeated items.
    # The balance belongs to the account, so the history may come from any consent of the walk,
    # on the same side of the walk's payments (a settled payment changes the account; the walk
    # reads it again under a new consent after them: decision 55); one of the balance's own
    # consent comes first, then the one with the largest pages, then the one read first.
    history = summary.where(F.col("complete") & (F.col("duplicated_ids") == 0)).select("listing")
    signed = F.when(F.col("credit_debit_type") == "CREDITO", F.col("amount")).otherwise(-F.col("amount"))
    # Per usable history listing: its sum. An account can have several (page by page, and in one
    # page of 1000, of several consents).
    sums = (pages.where(F.col("operation") == TRANSACTIONS).join(history, "listing")
            .groupBy("walk_id", "account_id", "listing")
            .agg(F.max("page_size").alias("page_size"), F.min("seq").alias("first_seq"),
                 F.first("consent", ignorenulls=True).alias("history_consent"))
            .join(items.where(F.col("payment_type") == "TRANSACAO_EFETIVADA")
                  .groupBy("listing").agg(F.sum(signed).alias("total")), "listing", "left")
            .withColumn("expected", F.coalesce("total", F.lit(0).cast(AMOUNT))))
    own = F.coalesce(F.col("history_consent") == F.col("consent"), F.lit(False))
    after = F.coalesce(F.col("seq") >= F.col("payments_seq"), F.lit(False))
    history_after = F.coalesce(F.col("first_seq") >= F.col("payments_seq"), F.lit(False))
    sides = (silver_tables["balances"].join(silver_tables["payments_start"], "walk_id", "left")
             .select("interaction_id", after.alias("after")))
    usable_sums = (sums.join(silver_tables["payments_start"], "walk_id", "left")
                   .withColumn("history_after", history_after).drop("payments_seq"))
    bal = (silver_tables["balances"].join(sides, "interaction_id")
           .join(usable_sums, ["walk_id", "account_id"], "left")
           .withColumn("expected", F.when(F.col("history_after") == F.col("after"), F.col("expected")))
           .withColumn("listing", F.when(F.col("history_after") == F.col("after"), F.col("listing")))
           .withColumn("choice", F.row_number().over(Window.partitionBy("interaction_id").orderBy(
               F.coalesce(F.col("history_after") == F.col("after"), F.lit(False)).desc(), own.desc(),
               F.col("page_size").desc_nulls_last(), F.col("first_seq").asc_nulls_last(), "listing")))
           .where("choice = 1").drop("choice", "listing", "page_size", "first_seq", "history_consent", "total",
                                     "after", "history_after"))
    differs = F.col("available_amount") != F.col("expected")
    balance_checks = _check(bal, "balance.matches-transactions",
                            _when(differs, F.col("expected").isNull() | F.col("available_amount").isNull()),
                            F.when(differs, F.lit("/data/availableAmount/amount")),
                            F.when(differs, F.format_string("availableAmount %s, completed transactions add up to %s",
                                                            F.col("available_amount").cast("string"),
                                                            F.col("expected").cast("string"))))

    # consent.enforced: data is served only for a consent last read as AUTHORISED and not expired.
    calls = (silver_tables["accounts_calls"]).alias("c")
    reads = silver_tables["consent_reads"].alias("r")
    asof = (calls.join(reads, (F.col("c.walk_id") == F.col("r.walk_id")) & (F.col("c.consent") == F.col("r.consent_id"))
                       & (F.col("r.seq") < F.col("c.seq")), "left")
            .withColumn("rank", F.row_number().over(Window.partitionBy("c.interaction_id").orderBy(F.col("r.seq").desc_nulls_last())))
            .where("rank = 1")
            .select("c.run_id", "c.walk_id", "c.seq", "c.interaction_id", "c.operation", "c.ts",
                    F.col("r.consent_status").alias("consent_status"), F.col("r.expiration_ts").alias("expiration_ts"),
                    F.col("r.seq").alias("read_seq")))
    not_ok = (F.col("consent_status") != "AUTHORISED") | (F.col("expiration_ts").isNotNull() & (F.col("expiration_ts") < F.col("ts")))
    consent_checks = _check(asof, "consent.enforced", _when(not_ok, F.col("read_seq").isNull()),
                            F.when(not_ok, F.lit("status")),
                            F.when(not_ok, F.format_string("200 for a consent last read as %s", "consent_status")))

    # consent.extension-reflected: a consent read after a renewal shows the expiration the
    # renewal asked for. Only reads after a 201 renewal are judged; inconclusive when that
    # renewal's response failed the contract layer.
    renewals_df = silver_tables["renewals"]
    reads = _last_renewal(silver_tables["consent_reads"], renewals_df, "interaction_id").where(F.col("r_seq").isNotNull())
    stale = F.col("renewal_usable") & ~F.col("expiration_ts").eqNullSafe(F.col("requested_ts"))
    reflected_checks = _check(reads, "consent.extension-reflected", _when(stale, ~F.col("renewal_usable")),
                              F.when(stale, F.lit("/data/expirationDateTime")),
                              F.when(stale, F.format_string("expirationDateTime %s, the last renewal asked for %s",
                                                            F.col("expiration_ts").cast("string"),
                                                            F.col("requested_ts").cast("string"))))

    # extensions.history-consistent: newest first (requestDateTime not increasing), each renewal's
    # previousExpirationDateTime is the expiration of the next (older) one, and the newest one's
    # expiration is what the last renewal asked for (unknown when its response failed the
    # contract layer).
    items = silver_tables["extension_items"]
    following = Window.partitionBy("interaction_id").orderBy("item_index")
    chained = (items.withColumn("next_expiration", F.lead("expiration_ts").over(following))
               .withColumn("next_request", F.lead("request_ts").over(following))
               .withColumn("has_next", F.lead("item_index").over(following).isNotNull()))
    broken = chained.where(F.col("has_next") & (~F.col("previous_ts").eqNullSafe(F.col("next_expiration"))
                                                | (F.col("request_ts") < F.col("next_request"))))
    first_broken = broken.groupBy("interaction_id").agg(F.min("item_index").alias("broken_at"))
    pages_h = (items.groupBy("run_id", "walk_id", "seq", "interaction_id", "operation", "consent_id")
               .agg(F.min_by("expiration_ts", "item_index").alias("head_expiration"), F.count("*").alias("items")))
    hist = (_last_renewal(pages_h, renewals_df, "interaction_id").join(first_broken, "interaction_id", "left"))
    head_wrong = F.col("renewal_usable") & ~F.col("head_expiration").eqNullSafe(F.col("requested_ts"))
    wrong = F.col("broken_at").isNotNull() | F.coalesce(head_wrong, F.lit(False))
    unknown = F.col("r_seq").isNotNull() & ~F.col("renewal_usable")
    history_checks = _check(hist, "extensions.history-consistent", _when(wrong, unknown),
                            F.when(F.col("broken_at").isNotNull(), F.format_string("/data/%d", "broken_at"))
                            .when(wrong, F.lit("/data/0/expirationDateTime")),
                            F.when(F.col("broken_at").isNotNull(),
                                   F.format_string("renewal %d does not follow from the next one", "broken_at"))
                            .when(wrong, F.format_string("newest renewal ends %s, the last renewal asked for %s",
                                                         F.col("head_expiration").cast("string"),
                                                         F.col("requested_ts").cast("string"))))

    return (window_checks.unionByName(dup_checks).unionByName(next_checks).unionByName(total_checks)
            .unionByName(balance_checks).unionByName(consent_checks).unionByName(reflected_checks)
            .unionByName(history_checks).select(*CHECK_COLUMNS))


def _strings(values: list[str]) -> Column:
    return F.array(*[F.lit(v) for v in values])


def _groups(groups: list[list[str]]) -> Column:
    return F.array(*[_strings(g + [RESOURCES_READ]) for g in groups])


def expected_creation(asked: Column, business: Column) -> tuple[Column, Column]:
    """(the 422 codes the request must get, the permissions a 201 must grant), from our own
    reading of the groups: the request must be exactly a union of whole groups; the groups of
    products not offered and chosen one by one are removed from the grant; nothing functional
    left is SEM_PERMISSOES_FUNCIONAIS_RESTANTES."""
    def within(groups: Column) -> Column:
        return F.filter(groups, lambda g: F.size(F.array_except(g, asked)) == 0)

    covered = F.array_distinct(F.flatten(within(_groups([g for _, _, g in GROUPS]))))
    personal, firm = F.arrays_overlap(asked, _strings(PERSONAL)), F.arrays_overlap(asked, _strings(BUSINESS_REGISTRATION))
    keep = F.array_distinct(F.flatten(within(_groups([g for c, one_by_one, g in GROUPS
                                                       if not one_by_one or c in OFFERED]))))
    codes = F.filter(F.array(
        F.when(personal & firm, F.lit(GROUP_CODES[0])),
        F.when(firm & ~business, F.lit(GROUP_CODES[1])),
        F.when(business & personal, F.lit(GROUP_CODES[2])),
        F.when(F.size(F.array_except(asked, covered)) > 0, F.lit(GROUP_CODES[3]))), lambda c: c.isNotNull())
    nothing_left = F.size(F.array_except(keep, F.array(F.lit(RESOURCES_READ)))) == 0
    codes = F.when((F.size(codes) == 0) & nothing_left, F.array(F.lit(GROUP_CODES[4]))).otherwise(codes)
    return codes, F.filter(asked, lambda p: F.array_contains(keep, p))


def consent_rule_checks(tables: dict[str, DataFrame], ok: DataFrame, summary: DataFrame) -> DataFrame:
    """The three rules of the consent rules (decision 53)."""
    exchanges = tables["exchanges"]
    verdicts = tables["contract_results"].select("run_id", "interaction_id", F.col("verdict").alias("contract_verdict"))
    passed = exchanges.join(verdicts, ["run_id", "interaction_id"], "left").where(F.col("contract_verdict") != "fail")

    # consent.permission-groups / consent.permissions-granted: each creation the contract layer
    # passed (201 or 422), against what the request's permissions call for.
    body = F.from_json("response_body", CREATION_BODY)
    creations = (passed.where((F.col("operation") == CREATION) & F.col("status").isin(201, 422))
                 .withColumn("asked", F.from_json(F.get_json_object("request_body", "$.data.permissions"), T.ArrayType(S)))
                 .where(F.col("asked").isNotNull())
                 .withColumn("business", F.get_json_object("request_body", "$.data.businessEntity").isNotNull())
                 .withColumn("codes", F.array_sort(F.array_distinct(F.array_intersect(
                     F.transform(F.coalesce(body.getField("errors"), F.array()), lambda e: e.getField("code")),
                     _strings(GROUP_CODES)))))
                 .withColumn("granted", F.coalesce(body.getField("data").getField("permissions"), F.array().cast(T.ArrayType(S)))))
    expected_codes, expected_grant = expected_creation(F.col("asked"), F.col("business"))
    creations = creations.withColumn("expected_codes", F.array_sort(expected_codes)).withColumn("expected_grant", expected_grant)
    refused = creations.where(F.size("expected_codes") > 0)
    wrong_refusal = (F.col("status") != 422) | (F.col("codes") != F.col("expected_codes"))
    group_checks = _check(refused, "consent.permission-groups", _when(wrong_refusal),
                          F.when(F.col("status") != 422, F.lit("status")).when(wrong_refusal, F.lit("/errors")),
                          F.when(wrong_refusal, F.format_string("%d %s, the groups call for 422 %s", "status",
                                                                F.array_join("codes", ","), F.array_join("expected_codes", ","))))
    granted = creations.where(F.size("expected_codes") == 0)
    wrong_grant = (F.col("status") != 201) | (F.array_sort("granted") != F.array_sort("expected_grant"))
    grant_checks = _check(granted, "consent.permissions-granted", _when(wrong_grant),
                          F.when(F.col("status") != 201, F.lit("status")).when(wrong_grant, F.lit("/data/permissions")),
                          F.when(wrong_grant, F.format_string(
                              "granted %s, the groups call for %s", F.array_join(F.array_sort("granted"), ","),
                              F.array_join(F.array_sort("expected_grant"), ","))))

    # accounts.listed: an account served (200) under a consent is in that consent's last list
    # before it. Calls of a consent that listed nothing before are not judged; when that list is
    # not usable (not a 200 the contract layer passed, a page left out, an incomplete listing or a
    # repeated item) the call is inconclusive.
    lists = (exchanges.where((F.col("operation") == ACCOUNTS_LIST) & F.col("consent").isNotNull())
             .select(F.col("walk_id").alias("l_walk"), F.col("consent").alias("l_consent"), F.col("seq").alias("l_seq"),
                     _listing().alias("l_listing")))
    calls = ok.where(F.col("operation").startswith("accountsGetAccountsAccountId") & (F.col("status") == 200)
                     & F.col("consent").isNotNull()).withColumn("account_id", _account_id())
    last = Window.partitionBy("interaction_id").orderBy(F.col("l_seq").desc())
    judged = (calls.join(lists, (F.col("walk_id") == F.col("l_walk")) & (F.col("consent") == F.col("l_consent"))
                         & (F.col("l_seq") < F.col("seq")))
              .withColumn("rank", F.row_number().over(last)).where("rank = 1"))
    usable_lists = (summary.where(F.col("complete") & (F.col("duplicated_ids") == 0))
                    .join(tables["excluded_pages"].select("listing").distinct(), "listing", "left_anti")
                    .select(F.col("listing").alias("u_listing"), F.lit(True).alias("usable_list")))
    listed = (tables["listing_items"].where(F.col("operation") == ACCOUNTS_LIST)
              .select(F.col("listing").alias("i_listing"), F.col("item_id").alias("i_account"), F.lit(True).alias("listed"))
              .distinct())
    judged = (judged.join(usable_lists, F.col("l_listing") == F.col("u_listing"), "left")
              .join(listed, (F.col("l_listing") == F.col("i_listing")) & (F.col("account_id") == F.col("i_account")), "left"))
    unlisted = F.col("usable_list").isNotNull() & F.col("listed").isNull()
    listed_checks = _check(judged, "accounts.listed", _when(unlisted, F.col("usable_list").isNull()),
                           F.when(unlisted, F.lit("status")),
                           F.when(unlisted, F.format_string("account %s served, not in the consent's last list", "account_id")))

    # consent.renewal-approvals: a business renewal (with businessEntity) answered 201 although,
    # earlier in the walk, an account of the consent was refused as pending multiple approvals
    # (a 403 the contract layer passed). Without that evidence a receiver cannot tell: inconclusive.
    pending = (passed.where((F.col("status") == 403) & F.col("response_body").contains(PENDING) & F.col("consent").isNotNull())
               .select(F.col("walk_id").alias("p_walk"), F.col("consent").alias("p_consent"), F.col("seq").alias("p_seq")))
    renewed = (passed.where((F.col("operation") == RENEWAL) & (F.col("status") == 201)
                            & F.get_json_object("request_body", "$.data.businessEntity").isNotNull())
               .withColumn("consent_id", _consent_of_path()))
    evidence = (renewed.join(pending, (F.col("walk_id") == F.col("p_walk")) & (F.col("consent_id") == F.col("p_consent"))
                             & (F.col("p_seq") < F.col("seq")), "left")
                .groupBy("run_id", "walk_id", "seq", "interaction_id", "operation")
                .agg(F.count("p_seq").alias("pending_refusals")))
    approvals_checks = _check(evidence, "consent.renewal-approvals",
                              _when(F.col("pending_refusals") > 0, F.col("pending_refusals") == 0),
                              F.when(F.col("pending_refusals") > 0, F.lit("status")),
                              F.when(F.col("pending_refusals") > 0, F.format_string(
                                  "renewed without a redirect after %d refusal(s) pending multiple approvals", "pending_refusals")))
    return group_checks.unionByName(grant_checks).unionByName(listed_checks).unionByName(approvals_checks)


def build(exchanges: DataFrame, contract: DataFrame, client: DataFrame | None = None,
          status: DataFrame | None = None) -> dict[str, DataFrame]:
    """Every table of the run, by name. With the client's PCM reports and the holder's payment
    status reports (pcm/client, pcm/payment-status), the payment status rules too."""
    # Every rule reads the same small tables of one run: cached, so each rule's plan starts from
    # them instead of parsing the JSON again (the payment rules tripled the time without it).
    tables = {name: df.cache() for name, df in bronze(exchanges, contract).items()}
    ok = usable(tables["exchanges"], tables["contract_results"]).cache()
    tables.update({name: df.cache() for name, df in silver(ok).items()})
    tables["renewals"] = renewals(tables["exchanges"], ok)
    accounts_calls = ok.where(F.col("operation").startswith("accountsGet") & (F.col("status") == 200)
                              & F.col("consent").isNotNull())
    # Listing pages the contract layer left out (any status): only their place in the listing.
    excluded_pages = (tables["exchanges"].join(ok.select("interaction_id"), "interaction_id", "left_anti")
                      .where(F.col("operation").isin(LISTINGS))
                      .select("interaction_id", _listing().alias("listing"), _page().alias("page")))
    # Where each walk's payments begin (decision 55): a settled payment changes an account, so a
    # balance and a history on either side of it are not compared.
    payments_start = (tables["exchanges"].where(F.col("path").startswith(PAYMENTS_PREFIX))
                      .groupBy("walk_id").agg(F.min("seq").alias("payments_seq")))
    inputs = {**tables, "accounts_calls": accounts_calls, "excluded_pages": excluded_pages,
              "payments_start": payments_start}
    summary = listings(tables["listing_pages"], tables["listing_items"])
    from payment_rules import payment_rule_checks  # it needs nothing of this module

    data_checks = gold(inputs)
    balance_checks = data_checks.where(F.col("rule") == "balance.matches-transactions")
    checks = (data_checks.unionByName(consent_rule_checks(inputs, ok, summary))
              .unionByName(payment_rule_checks(inputs, summary, balance_checks)))
    if client is not None and status is not None:
        from status_rules import payment_status, status_reports, status_rule_checks

        tables["status_reports"] = status_reports(status)
        tables["payment_status"] = payment_status(client, status, tables["exchanges"], tables["contract_results"]).cache()
        checks = checks.unionByName(status_rule_checks(tables["payment_status"]))
    tables["business_checks"] = checks.select(*CHECK_COLUMNS)
    return tables
