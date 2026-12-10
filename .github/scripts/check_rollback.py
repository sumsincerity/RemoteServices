import asyncio

import httpx

from app.main import app


async def check():
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://candidate"
        ) as client:
            for path in ("/health", "/conversions"):
                response = await client.get(path)
                response.raise_for_status()
                if path == "/conversions" and not isinstance(response.json(), list):
                    raise ValueError(
                        "Выбранная версия не может прочитать историю конвертаций"
                    )
                print(f"Проверка версии для отката {path}: HTTP {response.status_code}")


asyncio.run(check())
