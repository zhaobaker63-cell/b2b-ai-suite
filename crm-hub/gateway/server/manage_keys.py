"""
CLI tool for administrators on CRM Gateway Server to generate and manage department keys.
Usage:
    python manage_keys.py init      # Generate initial SALES, PURCHASE, ADMIN keys
    python manage_keys.py list      # List all active/revoked keys metadata
    python manage_keys.py revoke <kid> # Revoke a key
"""
import sys
from pathlib import Path
from auth import KeyManager, VALID_ROLES


def main():
    km = KeyManager()
    if len(sys.argv) < 2:
        print("Usage: python manage_keys.py [init|list|generate <ROLE>|revoke <key_id>]")
        sys.exit(1)

    cmd = sys.argv[1].lower()

    if cmd == "init":
        print("=== Initializing Department API Keys ===")
        print("CRITICAL NOTICE: Save these keys securely. They will NOT be shown again in plaintext!\n")
        generated = {}
        for role in ["SALES", "PURCHASE", "ADMIN"]:
            kid, raw_key = km.generate_key(role, note=f"Initial provisioned {role} department key")
            generated[role] = (kid, raw_key)
            print(f"[{role} DEPARTMENT]")
            print(f"  Key ID : {kid}")
            print(f"  API Key: {raw_key}\n")
        print("=== Initialization Complete ===")

    elif cmd == "generate":
        if len(sys.argv) < 3:
            print("Usage: python manage_keys.py generate <ROLE>")
            sys.exit(1)
        role = sys.argv[2].upper()
        if role not in VALID_ROLES:
            print(f"Invalid role. Choose from {VALID_ROLES}")
            sys.exit(1)
        kid, raw_key = km.generate_key(role, note=f"Manual generated {role} key")
        print(f"Key generated successfully!")
        print(f"Role   : {role}")
        print(f"Key ID : {kid}")
        print(f"API Key: {raw_key}")

    elif cmd == "list":
        keys = km.list_keys_meta()
        print(f"=== Registered Keys ({len(keys)}) ===")
        for kid, info in keys.items():
            print(f"ID: {kid:14} | Role: {info['role']:8} | Status: {info['status']:7} | Created: {info['created_at'][:19]}")

    elif cmd == "revoke":
        if len(sys.argv) < 3:
            print("Usage: python manage_keys.py revoke <key_id>")
            sys.exit(1)
        kid = sys.argv[2]
        if km.revoke_key(kid):
            print(f"Key {kid} successfully REVOKED.")
        else:
            print(f"Key {kid} not found.")

    else:
        print(f"Unknown command: {cmd}")
        sys.exit(1)


if __name__ == "__main__":
    main()
