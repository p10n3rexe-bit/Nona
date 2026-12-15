from dataclasses import asdict, dataclass, field

from .db import dump

MODELS = [
    "Auto", "GLM 5.3 Flash", "Kimi K3", "GPT 6 Luna", "DeepSeek 4.1 Flash",
    "Gemini 4 Hydrogen", "Kimi k3.1 pro", "Qwen4 35B-A3B", "Qwen4 35B-A3B Uncensored",
]
PROVIDERS = {
    "nara": ("Nara Router", "https://router.bynara.id/v1"),
    "hub": ("AIHubMix", "https://aihubmix.com/v1"),
    "aether": ("AetherComputee", "https://api.aethercomputee.com/v1"),
    "million": ("100milionseek", "https://100milionseek.top/v1"),
    "silvr": ("SilvR AI", "https://api.silvrai.net/v1"),
    "infer": ("Inferway", "https://api.inferway.ai/v1"),
    "kit": ("Kitani", "https://api.kitani.ai/v1"),
    "forty": ("Fortytwo Engine", "https://api.fortytwo.network/v1"),
}


@dataclass(frozen=True)
class Route:
    id: str
    provider: str
    model: str
    upstream: str
    priority: int
    context: int
    output: int
    pricing: str
    rules: dict = field(default_factory=dict)
    input_text: bool = True
    input_image: bool = False
    input_audio: bool = False
    input_video: bool = False
    input_document_native: bool = False
    output_text: bool = True
    output_image: bool = False
    output_audio: bool = False
    streaming: bool = True
    tools: bool = False
    include_usage: bool = False
    verified: bool = True
    quota_scope: str = "account"
    transport: str = "chat-completions"
    output_field: str = "max_tokens"

    @property
    def endpoint(self):
        return PROVIDERS[self.provider][1]

    def spec(self):
        return {**asdict(self), "endpoint": self.endpoint}


# provider limits are upper bounds. An owner's confirmed account/IP limits may be lower.
ROUTES = {route.id: route for route in [
    Route("nara-glm", "nara", MODELS[1], "glm-5.3-flash-free", 10, 256000, 4096,
          "conditional"),
    Route("aether-glm", "aether", MODELS[1], "glm-5.3-flash", 20, 200000, 128000,
          "conditional", {"rpm": 30, "parallel": 20}, output_field=""),
    Route("hub-kimi", "hub", MODELS[2], "kimi-k3", 10, 1048576, 4096,
          "paid", input_image=True, output_field="max_completion_tokens"),
    Route("aether-gpt", "aether", MODELS[3], "gpt-6-luna", 10, 200000, 128000,
          "conditional", {"rpm": 30, "parallel": 20}, output_field=""),
    Route("aether-deepseek", "aether", MODELS[4], "deepseek-v4.1-flash", 10, 200000, 128000,
          "conditional", {"rpm": 30, "parallel": 20}, output_field=""),
    Route("million-deepseek", "million", MODELS[4], "deepseek-v4.1-flash-free", 20, 198000, 64000,
          "conditional", {"parallel": 5}),
    Route("forty-deepseek", "forty", MODELS[4], "deepseek/deepseek-v4.1-flash-1017:free",
          30, 1048576, 262144, "free",
          {"rpm": 10, "rph": 250, "iph": 500000, "oph": 100000, "ipd": 3000000, "opd": 1000000},
          input_image=True, include_usage=True, quota_scope="account_model"),
    Route("silvr-gemini", "silvr", MODELS[5], "gemini-4-hydrogen", 10, 1048576, 0,
          "conditional", verified=False),
    Route("silvr-kimi", "silvr", MODELS[6], "kimi-k3-1-pro", 10, 1000000, 0,
          "conditional", verified=False),
    Route("kit-qwen", "kit", MODELS[7], "qwen/qwen4-35b-a3b", 10, 32768, 4096,
          "conditional", {"rpm": 20, "rpd": 200}, include_usage=True),
    Route("infer-qwen-u", "infer", MODELS[8], "qwen/qwen4-35b-a3b-uncensored", 10,
          1048576, 262144, "conditional", {"tpd": 2000000}, include_usage=True,
          quota_scope="account_model"),
    Route("kit-qwen-u", "kit", MODELS[8], "qwen/qwen4-35b-a3b-uncensored", 20, 32768, 4096,
          "conditional", {"rpm": 20, "rpd": 200}, include_usage=True),
]}


async def seed(conn):
    for identifier, (name, _) in PROVIDERS.items():
        await conn.execute("INSERT OR IGNORE INTO providers(id,name) VALUES(?,?)", (identifier, name))
    for model in MODELS:
        await conn.execute("INSERT OR IGNORE INTO models VALUES(?)", (model,))
    for route in ROUTES.values():
        await conn.execute(
            """INSERT INTO model_routes(id,model,provider,spec,priority) VALUES(?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET spec=excluded.spec""",
            (route.id, route.model, route.provider, dump(route.spec()), route.priority),
        )
