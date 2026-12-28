"""Versioned 05 Search_Request models shared with MCP discovery."""
from typing import Any, Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field

class Condition(BaseModel):
    model_config = ConfigDict(extra="forbid")
    field: str = Field(min_length=1, max_length=80, description="Canonical field: ProductID, SKU_ID, source_id, external_id, product_name, Specifications, Material, MOQ, Price, Function_Tags, Scenario_Tags, Special_Features or a Profile performance field. Match CRM product identity with both source_id and external_id.")
    op: Literal["eq","neq","contains","lte","gte","lt","gt","range","in"] = "eq"
    value: Any

class Priority(BaseModel):
    model_config = ConfigDict(extra="forbid")
    field: str = Field(min_length=1, max_length=80)
    level: Literal["high","medium","low"] = "medium"
    goal: Literal["min","max"] | None = Field(default=None, description="Relative ordering of measurable values among matching products. Price compares reviewed offers on the same currency, unit and price term.")

class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    semantic_query: str = Field(default="", max_length=4000, description="Natural-language product name, features, use scenarios or similarity query, for example: 足弓支撑和缓冲示例品类. Put free text here, not in query/keywords/scenario.")
    product_category: str | None = Field(default=None, max_length=100, description="Optional exact category; omit to search all independent products.")
    hard_conditions: list[Condition] = Field(default_factory=list, max_length=30, description="Exact constraints. For the whole tag value use eq on Function_Tags, Scenario_Tags or Special_Features. Use Price_Currency, Price_Unit and Price_Term to scope a price comparison.")
    soft_conditions: list[Condition] = Field(default_factory=list, max_length=30)
    priority: list[Priority] = Field(default_factory=list, max_length=30)

ResultLimit = Annotated[int, Field(strict=True, ge=1, le=50)]
