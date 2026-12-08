from pydantic import BaseModel, Field

from app.domain.enums import Category, Severity


class AgentFinding(BaseModel):
    file_path: str
    new_line: int | None = None
    old_line: int | None = None
    severity: Severity
    category: Category
    title: str = Field(max_length=200)
    description: str
    suggestion: str = ""
    confidence: float = Field(ge=0, le=1)
    evidence: str = Field(min_length=1, description="Concrete code evidence (what you read) supporting the finding")


class AgentReport(BaseModel):
    findings: list[AgentFinding] = Field(default_factory=list)
    notes: str = ""


class AgentLimits(BaseModel):
    max_steps: int
    max_tool_calls: int
    max_tokens: int
    max_seconds: int


class AgentRunStats(BaseModel):
    steps: int = 0
    tool_calls: int = 0
    tokens: int = 0
    seconds: float = 0.0
    stopped_reason: str = "completed"  # completed | max_steps | max_tool_calls | max_tokens | timeout
    discarded_unparseable: bool = False

    @property
    def hit_limit(self) -> bool:
        return self.stopped_reason != "completed"
