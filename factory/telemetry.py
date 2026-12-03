"""Optional OpenTelemetry export. The SQLite event log remains authoritative."""
import os
import re
from contextlib import nullcontext

ID = re.compile(r"[A-Za-z0-9_-]{1,150}")
GIT_OBJECT_ID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
SHA256_DIGEST = re.compile(r"[0-9a-f]{64}")
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")
USAGE_ATTRIBUTES = {
    "input_tokens": "gen_ai.usage.input_tokens",
    "output_tokens": "gen_ai.usage.output_tokens",
    "total_tokens": "factory.model.usage.total_tokens",
}


def attributes_for(run, project):
    attributes = {
        "factory.project.id": run["project_id"],
        "factory.run.id": run["id"],
        "factory.run.attempt": run["attempt"],
        "factory.review.round": run["round"],
    }
    snapshot = project.get("chat_snapshot") or {}
    pr = run.get("pr") or {}
    for name, value, pattern in (
        ("factory.chat.session_id", project.get("source_session"), ID),
        ("factory.repository", snapshot.get("label"), REPOSITORY),
        ("factory.plan.checks_sha256", snapshot.get("checks_sha256"), SHA256_DIGEST),
        ("factory.plan.profile_sha256", project.get("profile_signature"), SHA256_DIGEST),
        ("factory.commit.base_sha", run.get("base_sha") or snapshot.get("base_sha"), GIT_OBJECT_ID),
        ("factory.commit.candidate_sha", run.get("candidate_sha"), GIT_OBJECT_ID),
        ("factory.pull_request.head_sha", pr.get("commit"), GIT_OBJECT_ID),
    ):
        if isinstance(value, str) and pattern.fullmatch(value):
            attributes[name] = value
    for name, value in (
        ("factory.plan.revision", project.get("approved_revision")),
        ("factory.pull_request.number", pr.get("number")),
    ):
        if type(value) is int and value > 0:
            attributes[name] = value
    return attributes


class Telemetry:
    def __init__(self):
        self.provider = None
        self.tracer = None
        self.current_span = None
        if os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT") or os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
            from opentelemetry import trace
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor

            self.provider = TracerProvider(resource=Resource.create({"service.name": "factory"}))
            self.provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(timeout=5)))
            self.tracer = self.provider.get_tracer("factory.workflow")
            self.current_span = trace.get_current_span

    def stage(self, run, project):
        if self.tracer is None:
            return nullcontext()
        return self.tracer.start_as_current_span(
            "factory.stage",
            attributes={**attributes_for(run, project), "factory.stage.name": run["state"]},
            record_exception=False, set_status_on_exception=False,
        )

    def stage_result(self, span, run, project, outcome):
        # Retain the attempt and review round from the beginning of this stage.
        final = attributes_for(run, project)
        final.pop("factory.run.attempt")
        final.pop("factory.review.round")
        span.set_attributes(final)
        span.set_attribute("factory.stage.outcome", outcome)

    def record_model(self, route_id, usage=None):
        if self.current_span is None:
            return
        span = self.current_span()
        if isinstance(route_id, str) and ID.fullmatch(route_id):
            span.set_attribute("factory.model.route_id", route_id)
        for key, attribute in USAGE_ATTRIBUTES.items():
            amount = (usage or {}).get(key)
            if type(amount) is int and 0 <= amount < 2**63:
                span.set_attribute(attribute, amount)

    def planning(self, repository, base_sha, profile_sha):
        if self.tracer is None:
            return nullcontext()
        attributes = {
            name: value
            for name, value, pattern in (
                ("factory.repository", repository, REPOSITORY),
                ("factory.commit.base_sha", base_sha, GIT_OBJECT_ID),
                ("factory.plan.profile_sha256", profile_sha, SHA256_DIGEST),
            )
            if isinstance(value, str) and pattern.fullmatch(value)
        }
        return self.tracer.start_as_current_span(
            "factory.planning", attributes=attributes, record_exception=False, set_status_on_exception=False,
        )

    def replay(self, replay_id, run, project):
        if self.tracer is None:
            return nullcontext()
        attributes = attributes_for(run, project) if run is not None else {}
        return self.tracer.start_as_current_span(
            "factory.replay",
            attributes={**attributes, "factory.replay.id": replay_id},
            record_exception=False, set_status_on_exception=False,
        )

    def close(self):
        if self.provider is not None:
            self.provider.shutdown()
