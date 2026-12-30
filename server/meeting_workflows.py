"""Source-linked meeting reports orchestrated with LangGraph and LangChain."""

from typing import Literal, TypedDict

from langchain_core.runnables import RunnableLambda
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, ConfigDict, Field

from knowledge_chunks import meeting_chunks
from workflow_store import WorkflowStore

Kind = Literal["summary", "follow_up_email", "progress", "unresolved"]
LABELS = {"summary": "Meeting summary and decisions",
          "follow_up_email": "Follow-up email draft",
          "progress": "Project progress report",
          "unresolved": "Unresolved discussions"}


class Claim(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(min_length=1, max_length=1000)
    source_ids: list[str] = Field(min_length=1, max_length=10)
    category: Literal["key_point", "decision", "update", "open"] = "key_point"


class Report(BaseModel):
    model_config = ConfigDict(extra="forbid")
    claims: list[Claim] = Field(max_length=20)
    subject: str | None = Field(default=None, max_length=200)
    body: str | None = Field(default=None, max_length=6000)


class WorkflowNotFound(Exception):
    pass


class WorkflowInputError(Exception):
    pass


class WorkflowState(TypedDict, total=False):
    user: str
    kind: Kind
    meeting_ids: list[str]
    evidence: list[dict]
    truncated: bool
    generated: dict
    result: dict


class MeetingWorkflows:
    def __init__(self, repository, llm_factory):
        self.repo = repository
        self.store = WorkflowStore(repository)
        self.llm_factory = llm_factory
        graph = StateGraph(WorkflowState)
        graph.add_node("load", self._load)
        graph.add_node("generate", self._generate)
        graph.add_node("validate", self._validate)
        graph.add_edge(START, "load")
        graph.add_edge("load", "generate")
        graph.add_edge("generate", "validate")
        graph.add_edge("validate", END)
        self.graph = graph.compile()

    def _load(self, state):
        meetings = []
        for meeting_id in state["meeting_ids"]:
            meeting = self.repo.get_for_user(state["user"], meeting_id)
            if meeting is None:
                raise WorkflowNotFound("A selected completed meeting was not found.")
            meetings.append(meeting)
        meetings.sort(key=lambda meeting: meeting["started_at"])
        chunks_by_meeting = []
        for meeting in meetings:
            chunks = meeting_chunks(state["user"], meeting)
            chunks_by_meeting.append([chunk for chunk in chunks if chunk["metadata"]["kind"] == "transcript"])
        quotas = [0] * len(chunks_by_meeting)
        while sum(quotas) < 20:
            previous = sum(quotas)
            for index, chunks in enumerate(chunks_by_meeting):
                if sum(quotas) < 20 and quotas[index] < len(chunks):
                    quotas[index] += 1
            if sum(quotas) == previous:
                break
        evidence = []
        for chunks, quota in zip(chunks_by_meeting, quotas):
            for position in range(quota):
                index = round(position * (len(chunks) - 1) / (quota - 1)) if quota > 1 else 0
                chunk = chunks[index]
                meta = chunk["metadata"]
                evidence.append({"source_id": f"S{len(evidence) + 1}", "text": chunk["text"],
                    **{key: meta[key] for key in ("meeting_id", "meeting_title", "start", "end")}})
        if not evidence:
            raise WorkflowInputError("The selected meetings have no transcript text.")
        return {"evidence": evidence, "truncated": sum(map(len, chunks_by_meeting)) > len(evidence)}

    def _generate(self, state):
        chain = RunnableLambda(lambda payload: self.llm_factory().generate_meeting_report(
            payload["kind"], payload["evidence"]))
        return {"generated": chain.invoke({"kind": state["kind"], "evidence": state["evidence"]})}

    def _validate(self, state):
        report = Report.model_validate(state["generated"])
        sources = {source["source_id"]: source for source in state["evidence"]}
        used = set()
        for claim in report.claims:
            if any(source_id not in sources for source_id in claim.source_ids):
                raise ValueError("Report contains an unknown source.")
            used.update(claim.source_ids)
        if state["kind"] == "follow_up_email" and (not report.subject or not report.body or not used):
            raise ValueError("Email draft requires a subject, body and cited claims.")
        return {"result": {"claims": [claim.model_dump() for claim in report.claims],
            "subject": report.subject if state["kind"] == "follow_up_email" else None,
            "body": report.body if state["kind"] == "follow_up_email" else None,
            "sources": [{key: value for key, value in source.items() if key != "text"}
                        for source_id, source in sources.items() if source_id in used],
            "partial": state["truncated"]}}

    def run(self, user, kind, meeting_ids):
        state = self.graph.invoke({"user": user, "kind": kind, "meeting_ids": meeting_ids})
        return self.store.save(user, kind, meeting_ids, state["result"])
