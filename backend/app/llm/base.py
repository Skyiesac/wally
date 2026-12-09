from abc import ABC, abstractmethod
import json
from typing import AsyncGenerator, TypeVar

from pydantic import BaseModel

ResponseModel = TypeVar("ResponseModel", bound=BaseModel)


ImageInput = tuple[str, bytes]


class LLMProvider(ABC):
    async def generate_with_images(self, prompt: str, system_prompt: str, images: list[ImageInput]) -> str:
        return await self.generate(prompt, system_prompt)

    async def generate_structured(
        self, prompt: str, system_prompt: str, response_model: type[ResponseModel],
    ) -> ResponseModel:
        schema = json.dumps(response_model.model_json_schema())
        response = await self.generate(
            prompt, f"{system_prompt}\nRespond with bare JSON only and conform to this JSON Schema:\n{schema}",
        )
        return response_model.model_validate_json(response)

    @abstractmethod
    async def generate(self, prompt: str, system_prompt: str) -> str:
        """Generate a complete response."""
        pass

    @abstractmethod
    async def generate_stream(self, prompt: str, system_prompt: str) -> AsyncGenerator[str, None]:
        """Generate a streaming response."""
        pass
