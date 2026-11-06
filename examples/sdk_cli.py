"""Original SDK console example. This is separate from the desktop demo."""

import asyncio
from pathlib import Path

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ResultMessage,
    TextBlock,
    ToolUseBlock,
)


async def main():
    options = ClaudeAgentOptions(
        cwd=str(Path(__file__).resolve().parents[1]),
        tools=["Read", "Glob", "Grep"],
        allowed_tools=["Read", "Glob", "Grep"],
        permission_mode="default",
        max_turns=5,
    )
    async with ClaudeSDKClient(options=options) as client:
        print("Claude Bot 已启动，输入 exit 退出。")
        while True:
            prompt = input("\n你 > ").strip()
            if prompt.lower() == "exit":
                break
            if not prompt:
                continue
            await client.query(prompt)
            async for msg in client.receive_response():
                if isinstance(msg, AssistantMessage):
                    for block in msg.content:
                        if isinstance(block, ToolUseBlock):
                            print(f"[工具调用] {block.name}")
                        elif isinstance(block, TextBlock):
                            print(f"[Claude] {block.text}")
                elif isinstance(msg, ResultMessage):
                    print(f"[本轮结束] {msg.subtype}, error={msg.is_error}")


if __name__ == "__main__":
    asyncio.run(main())
