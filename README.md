<div align="center">
  <h1>Repository Explorer</h1>
  <h3>See how a codebase fits together.</h3>
  <p>Paste a public GitHub repository and get an interactive map of its files, how they depend on each other, and why they were written the way they were.</p>
  <p>
    <a href="https://repository-explorer.replit.app">Try it live</a> ·
    <a href="#what-you-can-do">What you can do</a> ·
    <a href="#get-started">Get started</a> ·
    <a href="#documentation">Docs</a>
  </p>
</div>

## What you can do

- **See the repository as a graph**: its files and folders, with the imports between them drawn as edges.
- **Read a summary of every file**, and an overview of the whole project.
- **Open the architecture map**: 8 to 20 key files and folders in 2 to 6 groups, with the flows between them.
- **See why code changed**: the merged pull requests behind each file, with stated and inferred reasons kept apart.
- **Get a function explained**, in Python, JavaScript and TypeScript.
- **Ask a question** about a few lines, a file, the project overview or the architecture map.
- **Start on a large repository in a minute or two**: the graph appears within seconds, the most important files are summarized first, and the rest fill in behind them.

## How it's built

A FastAPI backend and a React + TypeScript viewer, with Claude Haiku 5.5 through the Claude API. Code resolves the imports and scores the files. The model writes the summaries and groups the architecture, and code checks every file path it returns against the real files before anything is drawn.

## Get started

Open [repository-explorer.replit.app](https://repository-explorer.replit.app) and paste the address of a public GitHub repository.

To run it yourself, copy `.env.example` to `.env` and add a Claude API key. Then:

```bash
cd backend
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000
```

```bash
cd frontend
npm install
npm run dev
```

`start.sh` runs both. The tests need no key:

```bash
cd backend && python -m unittest discover -s tests
```

## Documentation

| Need | Start here |
|---|---|
| Settings and keys | [.env.example](.env.example) · [frontend/.env.example](frontend/.env.example) |
| The API | `/docs` on a running backend, for example `http://localhost:8000/docs` |
| Running on Replit | [replit.md](replit.md) |

The design notes (the analysis pipeline, how files are scored, the model settings and measurements, the daily caps, the import rules per language, the data model and the limitations) are kept in my project log, outside this repository.
