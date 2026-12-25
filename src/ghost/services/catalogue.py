"""The services Ghost knows. Their addresses are fixed here, never read from a file."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SignIn:
    """Where one signs in to a service (D73). Fixed here: nothing a server says can move it."""

    issuer: str  # every endpoint must be on its host
    scope: str  # the fewest rights that do the job
    # Accept a reply without `iss`: only for a service that does not say that it sends it
    iss_optional: bool = False


@dataclass(frozen=True)
class Service:
    id: str
    name: str
    url: str
    token: bool  # needs a token
    about: str
    how: str  # how to connect with the fewest rights
    default_tools: frozenset[str]  # ticked at the first connection (find, read, create)
    signin: SignIn | None = None  # can be connected by signing in
    prompt: str = ""  # what the prompt adds to the id, where the name says more (A224)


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
            prompt="Microsoft Learn",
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
            "Sign in, or paste a key: Linear > Settings > Security and access > personal API "
            "keys. Limit the key to one team and to the permissions you need.",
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
            signin=SignIn("https://mcp.linear.app", "read write"),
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
        Service(
            "notion",
            "Notion",
            "https://mcp.notion.com/mcp",
            False,
            "Search, read and create pages.",
            "You sign in on Notion's own page and choose what Ghost may see there.",
            frozenset({"notion-search", "notion-fetch", "notion-create-pages"}),
            signin=SignIn("https://mcp.notion.com", "default"),
        ),
        Service(
            "todoist",
            "Todoist",
            "https://ai.todoist.net/mcp",
            False,
            "Find, read and add tasks.",
            "You sign in on Todoist's own page. Ghost asks to read and write, not to delete.",
            frozenset(
                {
                    "search",
                    "find-tasks",
                    "find-tasks-by-date",
                    "find-projects",
                    "find-sections",
                    "get-overview",
                    "add-tasks",
                }
            ),
            signin=SignIn("https://todoist.com", "data:read_write", iss_optional=True),
        ),
        Service(
            "atlassian",
            "Atlassian",
            "https://mcp.atlassian.com/v2/mcp",
            False,
            "Jira and Confluence: find, read and create issues and pages.",
            "You sign in on Atlassian's own page. Ghost asks to read, search and write, never to "
            "delete or manage.",
            frozenset(
                {
                    "searchJiraIssuesUsingJql",
                    "getJiraIssue",
                    "listJiraProjects",
                    "createJiraIssue",
                    "searchConfluence",
                    "getConfluenceContent",
                    "listConfluenceSpaces",
                    "createConfluenceContent",
                }
            ),
            signin=SignIn(
                "https://auth.atlassian.com/VCeDsk8ZHncYF1g234fKtc4lNipbBhu3",
                "offline_access "
                + " ".join(
                    f"{right}:{product}:agent-interface"
                    for product in ("jira", "confluence")
                    for right in ("read", "search", "write")
                ),
                iss_optional=True,
            ),
            prompt="Jira, Confluence",
        ),
    )
}
