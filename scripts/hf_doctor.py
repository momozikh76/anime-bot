import os
from huggingface_hub import HfApi

api = HfApi(token=os.environ["HF_TOKEN"])
user = api.whoami()["name"]
print("user:", user)

try:
    for s in api.list_spaces(author=user):
        print("space:", s.id, "sdk:", getattr(s, "sdk", None), "private:", getattr(s, "private", None))
except Exception as exc:
    print("list failed:", exc)

for repo in (f"{user}/anime-downloader-bot",):
    try:
        rt = api.get_space_runtime(repo_id=repo)
        print("runtime:", repo, "stage:", rt.stage, "hardware:", rt.hardware,
              "requested:", getattr(rt, "requested_hardware", None), "raw:", getattr(rt, "raw", {}))
    except Exception as exc:
        print("runtime failed:", repo, exc)

try:
    files = api.list_repo_files(repo_id=f"{user}/anime-downloader-bot", repo_type="space")
    print("files:", len(files), files[:15])
except Exception as exc:
    print("files failed:", exc)
