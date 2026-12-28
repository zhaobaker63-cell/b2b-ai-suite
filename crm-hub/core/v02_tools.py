"""Compatible MCP registration facade; business handlers live in business_queries."""
from business_queries import DOCUMENT_TOOLS as TOOL_NAMES, LIMIT, YEAR, SEARCH, ID_VALUE, Family, window
from business_queries import register_documents as register_tools

async def local_cli():
    from data_service import local_cli as run
    run()

if __name__ == "__main__":
    from data_service import local_cli
    local_cli()
