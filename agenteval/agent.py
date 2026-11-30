# the customer support agent, a small langgraph graph:
# the llm decides, the tools act, and it loops till the llm answers without a tool call.
# each agent version is a yaml file in agents/ (model, prompt, retry behaviour),
# so a new version is a new file and the evals can compare it with the old ones
import yaml
from langchain_core.messages import SystemMessage
from langgraph.graph import START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode, tools_condition

from agenteval import settings


def list_agents() -> list[str]:
    # v1, v2, ... v10 sorted like numbers, not like text
    names = [p.stem for p in settings.AGENTS_DIR.glob("*.yaml")]
    return sorted(names, key=lambda n: (len(n), n))


def load_agent(name: str) -> dict:
    path = settings.AGENTS_DIR / f"{name}.yaml"
    if not path.exists():
        raise FileNotFoundError(f"no agent version {name!r}, have: {', '.join(list_agents())}")
    version = yaml.safe_load(path.read_text())
    version["name"] = name
    version["prompt_text"] = (settings.AGENTS_DIR / version["prompt"]).read_text()
    version.setdefault("tool_retries", 0)
    version.setdefault("idempotency_keys", False)
    version.setdefault("max_steps", 12)
    return version


def build_agent(version: dict, model, tools: list, today: str):
    system = SystemMessage(version["prompt_text"].replace("{today}", today))

    # the llm step
    async def call_model(state: MessagesState):
        response = await model.ainvoke([system, *state["messages"]])
        return {"messages": [response]}

    graph = StateGraph(MessagesState)
    graph.add_node("agent", call_model)
    graph.add_node("tools", ToolNode(tools))
    graph.add_edge(START, "agent")
    # tool calls go to the tools node, a plain answer ends the turn
    graph.add_conditional_edges("agent", tools_condition)
    graph.add_edge("tools", "agent")
    return graph.compile()
