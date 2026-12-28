"""Optional product source bound to the desktop updater's published catalog.

This wrapper does not change or rebuild the stable desktop application. SQL
connections still use its existing dedicated Windows reader and read-only guard.
"""
import argparse
from pathlib import Path
from pydantic import ConfigDict, validate_call
from crm_updater_gui.controller import Controller
from mcp_adapter import build_server
from product_catalog import register_product_source


def desktop_source(state_dir):
    service = Controller(state_dir).mcp().data_service
    register_product_source(service.registry, service)
    service.functions = service.registry.functions
    service.validated = {name: validate_call(config=ConfigDict(extra='forbid'))(fn)
                         for name, fn in service.functions.items()}
    return build_server(service)


def main():
    parser = argparse.ArgumentParser(description='Read products from the desktop published snapshot')
    parser.add_argument('--desktop-state-dir', type=Path, required=True)
    args = parser.parse_args()
    desktop_source(args.desktop_state_dir).run(transport='stdio')


if __name__ == '__main__':
    main()
