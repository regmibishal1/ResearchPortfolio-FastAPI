from fastapi import APIRouter
from pydantic import BaseModel

router = APIRouter()


class LivenessResponse(BaseModel):
    status: str


@router.get("/health", response_model=LivenessResponse)
async def api_health() -> LivenessResponse:
    return LivenessResponse(status="ok")
