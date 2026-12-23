#!/usr/bin/env python3
import os
import re
import sys

os.umask(0o077)  # as in bot.py

import database

def main():
    print("=== Deltachat WebPreview Admin Configuration ===")
    
    current_email = database.get_config("admin_dc_email")
    current_fp = database.get_admin_fingerprint()
    
    print(f"Current Admin Email: {current_email or 'Not set'}")
    print(f"Current Admin Fingerprint: {current_fp or 'Not set'}")
    print("\nLeave blank to keep current value, type 'clear' to remove.")
    
    new_email = input("New Admin Email: ").strip()
    new_fp = input("New Admin Fingerprint (e.g. 5A3B...): ").strip()

    if new_fp.lower() == 'clear':
        database.set_admin_fingerprint("")
    elif new_fp:
        # clean up spaces/colons just in case
        cleaned_fp = new_fp.upper().replace(" ", "").replace(":", "")
        if not re.fullmatch(r"[0-9A-F]{40}|[0-9A-F]{64}", cleaned_fp):
            print("\n❌ That is not a key fingerprint (40 or 64 hex digits). Nothing changed.")
            return
        database.set_admin_fingerprint(cleaned_fp)

    if new_email.lower() == 'clear':
        database.set_config("admin_dc_email", "")
    elif new_email and database.get_admin_fingerprint():
        database.set_config("admin_dc_email", new_email)
    elif new_email:
        print("\n❌ The address was not saved: the admin is recognised by the key fingerprint.")

    print("\n✅ Admin configuration updated.")
    if not database.get_admin_fingerprint():
        print("No admin fingerprint is stored. To claim the bot, send it this in a private chat:")
        chosen = len(os.environ.get('ADMIN_INIT_TOKEN', '').strip()) >= 8  # as in bot.py
        print(f"/initadmin {'<the value of ADMIN_INIT_TOKEN>' if chosen else database.get_or_create_admin_token()}")
    
if __name__ == "__main__":
    main()
