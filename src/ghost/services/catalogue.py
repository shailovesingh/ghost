"""The services Ghost knows. Their addresses are fixed here, never read from a file."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Service:
    id: str
    name: str
    url: str
    token: bool  # needs a token
    about: str
    how: str  # how to connect with the fewest rights
    default_tools: frozenset[str]  # ticked at the first connection (find, read, create)


CATALOGUE: dict[str, Service] = {
    s.id: s
    for s in (
        Service(
            "learn",
            "Microsoft Learn",
            "https://learn.microsoft.com/api/mcp",
            False,
            "Search and read Microsoft's documentation.",
            "No account needed.",
            frozenset(
                {
                    "microsoft_docs_search",
                    "microsoft_code_sample_search",
                    "microsoft_docs_fetch",
                }
            ),
        ),
        Service(
            "deepwiki",
            "DeepWiki",
            "https://mcp.deepwiki.com/mcp",
            False,
            "Ask about public GitHub repositories.",
            "No account needed.",
            frozenset({"read_wiki_structure", "read_wiki_contents", "ask_wiki_question"}),
        ),
        Service(
            "github",
            "GitHub",
            "https://api.githubcopilot.com/mcp/",
            True,
            "Find, read and open issues and pull requests in your repositories.",
            "github.com > Settings > Developer settings > Fine-grained tokens. Choose only the "
            "repositories you need; give Issues read and write, and Contents read-only.",
            frozenset(
                {
                    "search_repositories",
                    "get_file_contents",
                    "list_issues",
                    "search_issues",
                    "issue_read",
                    "issue_write",
                    "add_issue_comment",
                }
            ),
        ),
        Service(
            "linear",
            "Linear",
            "https://mcp.linear.app/mcp",
            True,
            "Find, read and create issues.",
            "Linear > Settings > Security and access > personal API keys. Limit the key to one "
            "team and to the permissions you need.",
            frozenset(
                {
                    "list_issues",
                    "get_issue",
                    "create_issue",
                    "save_issue",
                    "list_teams",
                    "list_projects",
                    "get_project",
                }
            ),
        ),
        Service(
            "airtable",
            "Airtable",
            "https://mcp.airtable.com/mcp",
            True,
            "Find, read and add records.",
            "airtable.com/create/tokens. Give access to one base only, with the scopes to read "
            "its schema and records, and to write records only if Ghost should add them.",
            frozenset(
                {
                    "list_bases",
                    "search_bases",
                    "list_tables_for_base",
                    "get_table_schema",
                    "list_records_for_table",
                    "create_records_for_table",
                }
            ),
        ),
    )
}
