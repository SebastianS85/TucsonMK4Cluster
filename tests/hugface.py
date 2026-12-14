from huggingface_hub import HfApi, hf_hub_download

REPO = "commaai/commaCarSegments"
api = HfApi()

# 1. Szukamy dokładnej nazwy folderu z Tucsonem w repozytorium
root_items = list(api.list_repo_tree(repo_id=REPO, repo_type="dataset", recursive=False))
tucson_folders = [item.path for item in root_items if "TUCSON" in item.path.upper()]
print("Znalezione foldery:", tucson_folders)

if not tucson_folders:
    raise RuntimeError(f"Brak folderu TUCSON. Dostępne: {[i.path for i in root_items[:10]]}")

# 2. Pobieramy ścieżkę pierwszego pliku rlog.zst z pierwszego pasującego folderu
target_file = None
for item in api.list_repo_tree(repo_id=REPO, repo_type="dataset", path_in_repo=tucson_folders[0], recursive=True):
    if item.path.endswith("rlog.zst"):
        target_file = item.path
        break

if not target_file:
    raise RuntimeError(f"Nie znaleziono pliku rlog.zst w {tucson_folders[0]}")

print("Pobieram:", target_file)
local_path = hf_hub_download(
    repo_id=REPO,
    filename=target_file,
    repo_type="dataset",
    local_dir="."
)
print("Gotowe! Plik zapisany w:", local_path)