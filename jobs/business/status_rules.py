"""The payment status rules (v3.1.0; decision 61): the holder's reports to the PCM's Payment Status
API (`/report-api/v1/payments/status`) against what the receiver saw of the same payments
(docs/business-rules.md#payment-status-reports).

The unit is the payment (`interaction_id` `payment-status:<paymentId>`, the proxy's label). Its
side as the receiver saw it: the client's PCM reports of the payments it created (the
`paymentList` and the `paymentType` of POST /pix/payments answered 201) and the statuses the walk
was served (the first final status read, from the exchanges the contract layer did not fail).
The holder's side: its status reports, each with the time it was sent (`sent_at`).

By the portal's pages of 2026-11-17:

- reporting.status-report-missing: a payment the client reported has no status report
  (2084667493); a scheduled payment neither rejected nor cancelled is schd-missing's.
- reporting.payment-type-mismatch: a status report's `paymentType` is not the payment's.
- reporting.final-status-mismatch: the final status reported is not the one the walk was served;
  inconclusive when the walk read no final status.
- reporting.reason-missing: an RJCT or a CANC without its `statusReasonCode`.
- reporting.schd-missing: a scheduled payment, neither rejected nor cancelled (by its reports and
  by what the walk was served), has no SCHD report. One the walk leaves SCHD has no other report,
  so with its SCHD left out nothing is reported: this rule, the more specific, takes it.
- reporting.status-report-late: a report sent after 08:00 in Brasília of the day after its
  event (1215954945); a discarded report is not judged.
- reporting.status-report-discarded: a report the PCM discards (2253488217): an `eventDateTime`
  more than 7 days before its sending or more than 5 minutes after it, or a property outside the
  pinned PaymentStatusRequest.
- reporting.invalid-reason-code: a reason outside the codes of its status (2084667477).

The other rules judge every report sent, the discarded ones too, so one defect makes one rule
fire (decision 61). Where the client's side depends on a creation the contract layer failed (its
`paymentId` may be the broken field), the rules that need it are inconclusive.
"""

from __future__ import annotations

from pyspark.sql import Column, DataFrame
from pyspark.sql import functions as F
from pyspark.sql import types as T

from payment_rules import FINAL, _rank, payment_exchanges, served_payments

BRASILIA = "America/Sao_Paulo"
UNIT = "payment-status:"
OPERATION = "pcmPaymentStatus"
FINALS = ["ACSC", "RJCT", "CANC"]
WITH_REASON = ["RJCT", "CANC"]
# PaymentStatusRequest of the pinned specs/upstream/pcm.yml (a test compares them).
PROPERTIES = ["eventDateTime", "consentId", "clientOrgId", "paymentId", "paymentStatus", "paymentType",
              "statusReasonCode"]
# The reasons the PCM accepts per status (portal page 2084667477, 2026-11-17). The Pix API 5.0.0
# declares fewer rejection codes (EnumRejectionReasonType, 19): the PCM's list is the one judged.
CANCEL_REASONS = ["CANCELADO_AGENDAMENTO", "CANCELADO_PENDENCIA", "CANCELADO_MULTIPLAS_ALCADAS"]
REJECT_REASONS = [
    "AUTENTICACAO_DIVERGENTE", "COBRANCA_INVALIDA", "CONSENTIMENTO_INVALIDO", "CONTA_NAO_PERMITE_PAGAMENTO",
    "CONTAS_ORIGEM_DESTINO_IGUAIS", "DETALHE_PAGAMENTO_INVALIDO", "DETALHE_TENTATIVA_INVALIDO",
    "FALHA_AGENDAMENTO_PAGAMENTOS", "FALHA_INFRAESTRUTURA", "FALHA_INFRAESTRUTURA_DETENTORA",
    "FALHA_INFRAESTRUTURA_DICT", "FALHA_INFRAESTRUTURA_ICP", "FALHA_INFRAESTRUTURA_PSP_RECEBEDOR",
    "FALHA_INFRAESTRUTURA_SPI", "FLUXO_NAO_SUPORTADO_PRODUTO", "FORA_PRAZO_PERMITIDO",
    "LIMITE_PERIODO_QUANTIDADE_EXCEDIDO", "LIMITE_PERIODO_VALOR_EXCEDIDO", "LIMITE_TENTATIVAS_EXCEDIDO",
    "LIMITE_VALOR_TOTAL_CONSENTIMENTO_EXCEDIDO", "LIMITE_VALOR_TRANSACAO_CONSENTIMENTO_EXCEDIDO", "NAO_INFORMADO",
    "PAGAMENTO_DIVERGENTE_CONSENTIMENTO", "PAGAMENTO_RECUSADO_DETENTORA", "PAGAMENTO_RECUSADO_SPI",
    "QRCODE_INVALIDO", "REJEITADO_USUARIO", "SALDO_INSUFICIENTE", "TEMPO_EXPIRADO_AUTORIZACAO",
    "TEMPO_EXPIRADO_CONSUMO", "TITULARIDADE_INCONSISTENTE", "VALOR_ACIMA_LIMITE", "VALOR_INVALIDO"]
MAX_AGE_DAYS = 7
MAX_AHEAD_SECONDS = 5 * 60

S = T.StringType()
# pcm/client/run=<id>/: the client's PCM reports (only what these rules read).
CLIENT_SCHEMA = T.StructType([
    T.StructField("run_id", S), T.StructField("walk_id", S), T.StructField("sent_at", S),
    T.StructField("report", T.StructType([
        T.StructField("endpoint", S), T.StructField("httpMethod", S), T.StructField("statusCode", T.IntegerType()),
        T.StructField("fapiInteractionId", S),
        T.StructField("additionalInfo", T.StructType([
            T.StructField("consentId", S), T.StructField("paymentType", S),
            T.StructField("paymentList", T.ArrayType(T.StructType([
                T.StructField("paymentId", S), T.StructField("consentId", S), T.StructField("status", S)]))),
        ])),
    ])),
])
# pcm/payment-status/run=<id>/: the holder's reports, every property kept (a map), as sent.
STATUS_SCHEMA = T.StructType([T.StructField("run_id", S), T.StructField("sent_at", S),
                              T.StructField("report", T.MapType(S, S))])
CHECK_COLUMNS = ["run_id", "walk_id", "seq", "interaction_id", "operation", "rule", "outcome", "pointer", "detail"]


def _strings(values: list[str]) -> Column:
    return F.array(*[F.lit(v) for v in values])


def status_reports(status: DataFrame) -> DataFrame:
    """Bronze: one row per report sent, its properties apart and the map kept."""
    r = F.col("report")
    return status.select(
        "run_id", F.to_timestamp("sent_at").alias("sent_at"), r["paymentId"].alias("payment_id"),
        r["consentId"].alias("consent_id"), r["clientOrgId"].alias("client_org_id"),
        r["paymentStatus"].alias("payment_status"), r["paymentType"].alias("payment_type"),
        r["statusReasonCode"].alias("status_reason_code"), r["eventDateTime"].alias("event_date_time"),
        F.array_sort(F.map_keys(r)).alias("properties"))


def _deadline(event: Column) -> Column:
    """08:00 in Brasília of the day after the event's day in Brasília, in UTC."""
    day = F.date_add(F.to_date(F.from_utc_timestamp(event, BRASILIA)), 1)
    return F.to_utc_timestamp(F.to_timestamp(F.concat(day.cast("string"), F.lit(" 08:00:00"))), BRASILIA)


def judged_reports(reports: DataFrame) -> DataFrame:
    """Each report with what the PCM would say of it: discarded, late, its reason."""
    event = F.to_timestamp("event_date_time")
    seconds = F.col("event_ts").cast("long") - F.col("sent_at").cast("long")
    unknown = F.array_except("properties", _strings(PROPERTIES))
    reason = F.col("status_reason_code")
    valid = (F.when(F.col("payment_status") == "RJCT", F.array_contains(_strings(REJECT_REASONS), reason))
             .when(F.col("payment_status") == "CANC", F.array_contains(_strings(CANCEL_REASONS), reason)))
    return (reports.withColumn("event_ts", event)
            .withColumn("unknown_properties", unknown)
            .withColumn("discarded", F.when(F.size(unknown) > 0, F.lit("unknown-property"))
                        .when(seconds < -MAX_AGE_DAYS * 86400, F.lit("older-than-7-days"))
                        .when(seconds > MAX_AHEAD_SECONDS, F.lit("in-the-future")))
            .withColumn("deadline", _deadline(F.col("event_ts")))
            .withColumn("late", F.col("discarded").isNull() & (F.col("sent_at") > F.col("deadline")))
            .withColumn("reason_missing", F.col("payment_status").isin(WITH_REASON)
                        & (F.coalesce(reason, F.lit("")) == ""))
            .withColumn("reason_invalid", F.col("payment_status").isin(WITH_REASON)
                        & (F.coalesce(reason, F.lit("")) != "") & ~F.coalesce(valid, F.lit(False))))


def client_payments(client: DataFrame, exchanges: DataFrame, contract: DataFrame) -> DataFrame:
    """The payments the client reported creating (POST /pix/payments answered 201), with the
    creation's place in the walk and whether the contract layer let it through."""
    r = F.col("report")
    created = (client.where(r["endpoint"].endswith("/pix/payments") & (r["httpMethod"] == "POST")
                            & (r["statusCode"] == 201))
               .select("run_id", r["fapiInteractionId"].alias("interaction_id"),
                       r["additionalInfo"]["paymentType"].alias("client_type"),
                       F.explode(r["additionalInfo"]["paymentList"]).alias("item"))
               .select("run_id", "interaction_id", "client_type", F.col("item.paymentId").alias("payment_id"))
               .where(F.col("payment_id").isNotNull()))
    verdicts = contract.select("run_id", "interaction_id", F.col("verdict").alias("contract_verdict"))
    place = exchanges.select("run_id", "interaction_id", "walk_id", "seq")
    return (created.join(place, ["run_id", "interaction_id"], "left").join(verdicts, ["run_id", "interaction_id"], "left")
            .withColumn("creation_judged", F.coalesce(F.col("contract_verdict"), F.lit("pass")) != "fail")
            .groupBy("run_id", "payment_id")
            .agg(F.first("client_type", ignorenulls=True).alias("client_type"), F.min("walk_id").alias("walk_id"),
                 F.min("seq").alias("seq"), F.min(F.col("creation_judged").cast("int")).cast("boolean")
                 .alias("creation_judged")))


def observed_finals(exchanges: DataFrame, contract: DataFrame) -> DataFrame:
    """The first final status the walk was served for each payment (exchanges the contract layer
    did not fail)."""
    served = served_payments(payment_exchanges(exchanges, contract))
    finals = served.where(F.col("judged") & (_rank(F.col("payment_status")) == FINAL))
    return (finals.groupBy("run_id", "payment_id")
            .agg(F.min_by("payment_status", "seq").alias("observed_final")))


def payment_status(client: DataFrame, status: DataFrame, exchanges: DataFrame, contract: DataFrame) -> DataFrame:
    """Silver: one row per payment (either side), the receiver's view against the holder's reports."""
    reports = judged_reports(status_reports(status))
    holder = reports.groupBy("run_id", "payment_id").agg(
        F.count("*").alias("reports"),
        F.array_sort(F.collect_set("payment_type")).alias("reported_types"),
        F.array_sort(F.collect_set(F.when(F.col("payment_status").isin(FINALS), F.col("payment_status"))))
        .alias("reported_finals"),
        F.max((F.col("payment_status") == "SCHD").cast("int")).cast("boolean").alias("has_schd"),
        F.max(F.col("payment_status").isin(WITH_REASON).cast("int")).cast("boolean").alias("has_reason_status"),
        F.array_sort(F.collect_list(F.when(F.col("reason_missing"), F.col("payment_status")))).alias("reason_missing"),
        F.array_sort(F.collect_list(F.when(F.col("reason_invalid"), F.concat_ws(":", "payment_status",
                                                                                "status_reason_code"))))
        .alias("reason_invalid"),
        F.array_sort(F.collect_list(F.when(F.col("discarded").isNotNull(), F.concat_ws(":", "payment_status",
                                                                                       "discarded"))))
        .alias("discarded"),
        F.array_sort(F.collect_list(F.when(F.col("late"), F.concat_ws(
            " ", "payment_status", F.date_format("sent_at", "yyyy-MM-dd'T'HH:mm:ss'Z'"),
            F.date_format("deadline", "yyyy-MM-dd'T'HH:mm:ss'Z'"))))).alias("late"))
    return (client_payments(client, exchanges, contract)
            .join(holder, ["run_id", "payment_id"], "full")
            .join(observed_finals(exchanges, contract), ["run_id", "payment_id"], "left")
            .withColumn("reports", F.coalesce("reports", F.lit(0)))
            .withColumn("interaction_id", F.concat(F.lit(UNIT), "payment_id"))
            .withColumn("operation", F.lit(OPERATION)))


def _check(df: DataFrame, rule: str, finding: Column, inconclusive: Column | None, pointer: str, detail: Column) -> DataFrame:
    outcome = F.when(finding, "finding").otherwise("pass")
    if inconclusive is not None:
        outcome = F.when(inconclusive, "inconclusive").otherwise(outcome)
    found = outcome == "finding"
    return df.select("run_id", "walk_id", "seq", "interaction_id", "operation", F.lit(rule).alias("rule"),
                     outcome.alias("outcome"), F.when(found, F.lit(pointer)).alias("pointer"),
                     F.when(found, detail).alias("detail"))


def status_rule_checks(payments: DataFrame) -> DataFrame:
    p = payments
    client = p.where(F.col("client_type").isNotNull())
    sent = p.where(F.col("reports") > 0)
    unjudged = ~F.col("creation_judged")
    # Scheduled, and neither rejected nor cancelled by its reports or by what the walk was served.
    pending = ((F.col("client_type") == "SCHEDULED") & ~F.coalesce(F.col("has_reason_status"), F.lit(False))
               & ~F.coalesce(F.col("observed_final").isin(WITH_REASON), F.lit(False)))
    missing = _check(client.where(~pending), "reporting.status-report-missing", F.col("reports") == 0,
                     (F.col("reports") == 0) & unjudged, "/report-api/v1/payments/status",
                     F.lit("no status report of a payment the client reported"))
    other_type = F.exists("reported_types", lambda t: t != F.col("client_type"))
    types = _check(sent.where(F.col("client_type").isNotNull()), "reporting.payment-type-mismatch", other_type, unjudged,
                   "/paymentType", F.format_string("reported %s, the payment is %s",
                                                   F.array_join("reported_types", ","), "client_type"))
    with_final = sent.where(F.size("reported_finals") > 0)
    other_final = F.col("reported_finals") != F.array(F.col("observed_final"))
    finals = _check(with_final, "reporting.final-status-mismatch", other_final, F.col("observed_final").isNull(),
                    "/paymentStatus", F.format_string("reported %s, the walk was served %s",
                                                      F.array_join("reported_finals", ","), "observed_final"))
    reasons = _check(sent.where(F.col("has_reason_status")), "reporting.reason-missing", F.size("reason_missing") > 0,
                     None, "/statusReasonCode", F.format_string("%s without a reason", F.array_join("reason_missing", ",")))
    schd = _check(client.where(pending), "reporting.schd-missing", ~F.coalesce(F.col("has_schd"), F.lit(False)),
                  unjudged, "/paymentStatus",
                  F.lit("a scheduled payment without its SCHD report"))
    late = _check(sent, "reporting.status-report-late", F.size("late") > 0, None, "sent_at",
                  F.format_string("sent after its deadline: %s", F.array_join("late", "; ")))
    discarded = _check(sent, "reporting.status-report-discarded", F.size("discarded") > 0, None, "report",
                       F.format_string("discarded: %s", F.array_join("discarded", ",")))
    invalid = _check(sent.where(F.col("has_reason_status")), "reporting.invalid-reason-code",
                     F.size("reason_invalid") > 0, None, "/statusReasonCode",
                     F.format_string("outside its status's codes: %s", F.array_join("reason_invalid", ",")))
    return (missing.unionByName(types).unionByName(finals).unionByName(reasons).unionByName(schd)
            .unionByName(late).unionByName(discarded).unionByName(invalid).select(*CHECK_COLUMNS))
