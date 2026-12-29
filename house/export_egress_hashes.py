"""Generate the cloud egress-guard env values from the LOCAL token map.

    python -m house.export_egress_hashes

Prints EGRESS_SALT and EGRESS_ALIAS_HASHES for the Cloud Run service config.
The configured protected-alias set is exported as salted SHA-256 hashes rather
than as a plaintext alias list."""

from __future__ import annotations

from house import config, scrub


def main() -> None:
    tmap = scrub.load_map_for_upload(config.TOKEN_MAP_PATH)
    hashes = scrub.salted_alias_hashes(tmap)
    print(f"EGRESS_SALT={tmap.salt}")
    print(f"EGRESS_ALIAS_HASHES={','.join(hashes)}")
    print(f"EGRESS_KNOWN_TOKENS={','.join(sorted(tmap.tokens()))}")
    print(f"# {len(hashes)} hashes from {config.TOKEN_MAP_PATH.name} — no plaintext exported")
    print("# (tokens are not secret — they let the cloud spot a SMUGGLED fake token)")


if __name__ == "__main__":
    main()
