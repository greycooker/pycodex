"""Spawn a child agent on another Codex profile (provider, API and model)."""

import copy

from .base_tool import BaseTool


class SpawnProfileAgentTool(BaseTool):
    name = "spawn_profile_agent"
    exec_only = False
    description = (
        "Spawns a child agent that runs on a different Codex profile, so it can use "
        "another model provider or API (for example a Claude, GPT or Gemini profile) "
        "while sharing this conversation's workspace, tools and agent tree. It "
        "behaves like spawn_agent: the child gets the canonical task name "
        "`<your path>/<task_name>`, can be addressed with send_message, "
        "followup_task, wait_agent, interrupt_agent and list_agents, and its final "
        "answer is reported back to you. The child starts without your history, "
        "so put all needed context in `message`. Use spawn_agent instead when the "
        "child should run on your own model setup."
    )
    input_schema = {
        "type": "object",
        "properties": {
            "task_name": {
                "type": "string",
                "description": "Task name for the new agent. Use lowercase letters, digits, and underscores.",
            },
            "profile": {
                "type": "string",
                "description": "Codex profile the new agent runs on.",
            },
            "message": {
                "type": "string",
                "description": "Complete initial task for the new agent, including needed context.",
            },
            "reasoning_effort": {
                "type": "string",
                "description": "Reasoning effort override. Omit to use the profile default.",
            },
        },
        "required": ["task_name", "profile", "message"],
        "additionalProperties": False,
    }
    output_schema = {
        "type": "object",
        "properties": {
            "task_name": {
                "type": "string",
                "description": "Canonical task name for the spawned agent.",
            },
        },
        "required": ["task_name"],
        "additionalProperties": False,
    }
    supports_parallel = False

    def __init__(self, agents_manager):
        self._agents_manager = agents_manager
        profiles = list(agents_manager.available_profiles())
        schema = copy.deepcopy(type(self).input_schema)
        schema["properties"]["profile"]["enum"] = profiles
        self.input_schema = schema
        self.description = type(self).description + (
            "\n\nAvailable profiles: {0}.".format(", ".join(profiles))
        )

    async def run(self, context, args):
        if set(args) - set(self.input_schema["properties"]):
            raise ValueError("unexpected spawn_profile_agent argument")
        agent_path = await self._agents_manager.spawn_agent(
            context.agent_id, args["task_name"], args["message"], "none",
            None, args.get("reasoning_effort"), (),
            profile=args["profile"],
        )
        return {"task_name": agent_path}
