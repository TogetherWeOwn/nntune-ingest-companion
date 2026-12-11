import sys
import tomllib

TOP = {
    "account_id",
    "assets",
    "compatibility_date",
    "env",
    "main",
    "migrations",
    "name",
    "observability",
    "preview_urls",
    "workers_dev",
}
ENV = {"containers", "durable_objects", "name", "routes"}


def shared(env):
    return {key: value for key, value in env.items() if key not in ("name", "routes")}


path = sys.argv[1] if len(sys.argv) > 1 else "wrangler.toml"
with open(path, "rb") as file:
    config = tomllib.load(file)
envs = config.get("env", {})

errors = [
    f"{path}: {key} is not allowed at the top level" for key in config.keys() - TOP
]
for name, env in envs.items():
    errors += [f"{path}: env.{name}.{key} is not allowed" for key in env.keys() - ENV]
if errors:
    errors.append(
        "The companion is prep-only: it binds only its assets and container, never an NNTune "
        "DB, KV or KEK, and publishes through NNTune's ingest API. Settings both environments "
        f"share go at the top level. If the key is neither, add it to TOP or ENV in {sys.argv[0]}."
    )
if envs.keys() != {"staging", "production"}:
    errors.append(f"{path}: define exactly env.staging and env.production")
elif shared(envs["staging"]) != shared(envs["production"]):
    errors.append(
        f"{path}: env.staging and env.production differ beyond name and routes; change both"
    )
sys.exit("\n".join(errors) or None)
