"""python -m providers.check : really call every provider, print the result, write source_status.json + data_snapshot.json."""
from . import hub

if __name__ == "__main__":
    _, status = hub.check_all(write=True)
    print(f"{'Provider':26} {'Status':18} {'Mode':11} Last success / errors")
    for p in status["providers"]:
        err = f" | {p['errors'][-1]}" if p["errors"] else ""
        print(f"{p['name']:26} {p['status']:18} {p['mode']:11} {p['last_success'] or '-'}{err}")
        for ep, st in p["availability"].items():
            if st != "ok":
                print(f"    {ep}: {st}")
