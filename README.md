<p align="center">
  <img src="docs/assets/tyrell-banner.svg" alt="Tyrell Agent Management — They work. You take the credit." width="100%">
</p>

# Tyrell Agent Management

**Independent coding agents. Isolated workspaces. One terminal.**

Tyrell brings **Codex**, **GitHub Copilot** and **OpenCode** agents together in a local terminal
app. Each agent has its own conversation, model, plan and working folder, so you
can run several tasks side by side and review their results in one place.

Follow progress in **Plan**, review changes in **Files**, and inspect commands and
running processes without filling the conversation with tool output. Agents can
also hand work and context to a new agent using another provider.

## Get started

Once the first release is available, install with Homebrew:

```sh
brew tap micke232/tyrell-agent-management https://github.com/micke232/tyrell-agent-management.git
brew install tyrell
```

Install the CLI for the provider(s) you want to use separately. You supply your
own model access; [OpenCode also supports local models](docs/opencode.md).
Tyrell's setup guides you through the connections:

```sh
tyrell setup
tyrell
```

Create an agent, choose its provider and model, then select a project folder in
**Setup**. Review its instructions and access settings, and send a task to begin.
You can also use an agent without a repository.

Try `tyrell demo` to explore the interface without connecting a provider.
See the [installation guide](docs/install.md) for provider setup and alternatives
to Homebrew. Keyboard and navigation help is available inside the app.

## Work in parallel with Git worktrees

A worktree gives an agent its own working directory within the same Git repository.
Your normal checkout stays on its current branch while agents work independently
on features, fixes or investigations.

```mermaid
flowchart TD
    repo["One Git repository"] --> normal["Your checkout"]
    repo --> a["Agent A · isolated worktree"]
    repo --> b["Agent B · isolated worktree"]
    a --> review["Review changes"]
    b --> review
    review --> branch["Prepare a local branch"]
    classDef system fill:#0b1411,stroke:#50745b,color:#b4ffc5;
    classDef human fill:#1d1911,stroke:#9c8050,color:#e0c38a;
    class repo,a,b system;
    class normal,review,branch human;
```

1. Choose a Git repository in **Setup**. Current checkout is the default; enable
   **Isolated worktree** when you need parallel branches or contexts.
2. Select a **Base branch** and send the agent its task. The first message creates
   its worktree; later messages reuse it.
3. Review the result in **Files**. Changes remain visible after the agent commits them.
4. When ready, choose **Local review branch → Prepare local branch…** and wait for
   the agent to confirm the branch and commit. You can then check it out locally.

Each worktree starts from a committed base. Your normal checkout's uncommitted
changes are left in place, and agents can start from different branches. Worktrees
share Git history, but have separate working files; they are not security sandboxes.

You choose the final branch name when the work is ready. Preparing it does not
push or merge automatically. Closing the app or archiving an agent keeps its
worktree on disk.

## Make it fit your project

**Setup** controls how an agent works: model preferences, project instructions,
quality checks, permissions and development servers. It can import package scripts
and applicable `AGENTS.md` guidance from a folder. Separate agent ports help avoid
collisions with your own development server.

**Settings** manages provider connections, terminal options and interface colors.
Closing the dashboard leaves the local background service running; reopen `tyrell`
to reconnect to your agents.

Tyrell is currently a preview. **macOS with Ghostty** is the primary tested setup;
Linux is experimental, and terminal support for mouse and clipboard features varies.

[Installation and troubleshooting](docs/install.md) · [Agent setup](docs/agent-setup.md)

### Skills and command discovery

Type `/` in Prompt to browse and filter commands. Use arrow keys to select and
Tab, Enter or a click to insert a command without sending it.

`/skills` lists skills from the selected provider and workspace. Codex uses its
app-server catalogue, Copilot uses its CLI catalogue (including plugins), and
OpenCode uses its native CLI discovery in Tyrell's `--pure` mode.
Use `/skill NAME TASK` to request one explicitly. Agents can also choose relevant
skills automatically and are instructed to announce their use.

Files defaults to uncommitted changes. Choose **Include branch commits** to view
committed branch changes as well. Shared workspaces are identified because a Git
diff cannot attribute edits to an individual agent.

Use ordinary prompts such as **“Move to my normal checkout and continue there”**
or **“Move the work to an isolated worktree.”** Tyrell performs the transfer as a
validated transaction with conflict checks, a recovery backup, verification and
rollback. The same thread, history and plan continue in the new workspace. CLI
users can choose explicitly with `tyrell start TASK_ID --local` or `--worktree`.

### Deliver changes directly to your checkout

If an isolated agent has already changed files, ask it naturally to **“apply the
changes locally to my branch.”** Tyrell recognizes this as **Deliver changes to
checkout**. It validates the repository, recorded base commit, current branch and
overlapping changes, then creates a recovery backup before applying tracked,
staged, unstaged, untracked and binary files uncommitted in the normal checkout.

The delivery never switches branches, commits, pushes or merges. Conflicts leave
the checkout untouched, and failures trigger a complete rollback. Successful
results open in **Files** and offer to continue the same session in the checkout.
