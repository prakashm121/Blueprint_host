from typing import List
from pydantic import BaseModel, Field

class RoadmapMilestone(BaseModel):
    title: str
    description: str
    category: str
    priority_order: int

class WeeklyTask(BaseModel):
    title: str = Field(..., description="Specific actionable task title")
    category: str = Field(
        ...,
        description="One of: DSA, Subjects, Resume, Projects, Company Preparation, Mock Interview",
    )
    priority: str = Field("Medium", description="One of: High, Medium, Low")
    estimated_minutes: int = Field(60, description="Estimated minutes between 30 and 120")

class WeeklyPlanOutput(BaseModel):
    tasks: List[WeeklyTask]

class DailyTask(BaseModel):
    title: str
    category: str
    estimated_minutes: int
    status: str = "Pending"
    source: str = "ai_daily_breakdown"
