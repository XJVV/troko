from pydantic import BaseModel


class SearchInput(BaseModel):
    query: str
    max_results: int = 10


class SearchMatch(BaseModel):
    path: str
    title: str
    score: float
    excerpt: str


class SearchResult(BaseModel):
    query: str
    matches: list[SearchMatch]
    total_count: int
