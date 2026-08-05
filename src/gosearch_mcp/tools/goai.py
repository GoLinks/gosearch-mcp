import re
from typing import Annotated

import httpx
from fastmcp import Context
from pydantic import BaseModel, Field

from gosearch_mcp.client import get_authorization_header, http_client


class Link(BaseModel):
    title: str = "Unknown source"
    url: str = ""
    service: str = ""
    service_name: str = ""

    @property
    def source_name(self) -> str:
        return self.service or self.service_name or "Unknown"


class Completion(BaseModel):
    message: str = ""
    links: list[Link] = []


class GoAIResponse(BaseModel):
    completion: Completion = Completion()
    conversation_id: int | str | None = None
    links: list[Link] = []


async def goai_response(
    prompt: Annotated[str, Field(description="The user's prompt to which the AI should respond.", min_length=1)],
    ephemeral: Annotated[bool, Field(description="If true, single response without creating a conversation.")] = True,
    ctx: Context | None = None,
) -> str:
    """Ask GoAI a question via the GoSearch /goai/v2/response API
    (https://www.gosearch.ai). GoAI generates an answer grounded in the
    user's organization knowledge base (the same content surfaced by the
    search tool) and returns the answer with citations.

    Use when the user asks a question that needs a synthesized answer
    rather than a list of links - e.g. 'how do I request PTO?' or
    'what's our refund policy?'. Read-only.
    """
    if ctx is None:
        raise PermissionError("Missing request context.")
    authorization = get_authorization_header(ctx)

    data = {"prompt": prompt, "ephemeral": ephemeral}

    try:
        response = await http_client.post(
            "/goai/v2/response",
            data=data,
            headers={"Authorization": authorization},
        )
    except httpx.TimeoutException:
        raise TimeoutError("Request to GoSearch API timed out.")
    except httpx.ConnectError:
        raise ConnectionError("Failed to connect to GoSearch API.")

    if response.status_code == 401:
        raise PermissionError("Invalid or expired access token.")
    if response.status_code == 429:
        raise RuntimeError("GoSearch rate limit exceeded. Please try again later.")
    if response.status_code != 200:
        raise RuntimeError(
            f"GoSearch /goai/v2/response API returned status {response.status_code}: "
            f"{response.text[:500]}"
        )

    return format_response(GoAIResponse.model_validate(response.json()))


def format_response(data: GoAIResponse) -> str:
    message = data.completion.message
    if not message:
        return "No response received."

    cited = {int(m) for m in re.findall(r"!\[(\d+)\]", message)}

    # v2 returns the cited resources on the completion
    links = data.completion.links or data.links
    if cited and links:
        sources = []
        for i in sorted(cited):
            if i <= len(links):
                link = links[i - 1]
                sources.append(f"  [{i}] {link.title}\n      Source: {link.source_name}\n      URL: {link.url}")
        if sources:
            return f"{message}\n\nSources:\n\n" + "\n\n".join(sources)

    return message
