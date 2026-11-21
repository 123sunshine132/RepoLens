"""HTTP entry point for ranked source evidence."""

from fastapi import APIRouter

from app.retrieval.hybrid import SearchRequest, SearchResponse, search_build

router = APIRouter()


@router.post("/search", response_model=SearchResponse)
async def search(body: SearchRequest) -> SearchResponse:
    return await search_build(body)
