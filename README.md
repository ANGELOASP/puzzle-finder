# PuzzleFinder

PuzzleFinder finds loose jigsaw pieces by comparing their image, color, and shape with the target on the puzzle box or board.

## Project layout

- `frontend/`: static web app, deployed on Vercel.
- `backend/`: FastAPI image-analysis API, deployed on Render.
- `supabase/migrations/`: ordered database schema for a dedicated Supabase project.

The app must use its own Supabase project. Do not configure it with the NEXUSHOME project.

## Supabase

Create a project in the separate PuzzleFinder organization, then apply the migrations:

```powershell
supabase link --project-ref <project-ref>
supabase db push
```

Set the project's Site URL and allowed redirect URLs to the Vercel production and preview domains under **Authentication → URL Configuration**.

## Render

Create a Blueprint from this repository using `render.yaml`. The service is configured to run from `backend/`. Set the prompted `SUPABASE_URL` and `SUPABASE_ANON_KEY` values from the dedicated Supabase project. Keep `REQUIRE_AUTH=true`.

The Render service's public URL is used by the frontend build as `PUZZLEFINDER_API_URL`.

## Vercel

Import this repository and use the repository root as the project root. Vercel reads `vercel.json` and builds the static site into `frontend/dist`.

Configure these environment variables for Production and Preview:

- `PUZZLEFINDER_API_URL`: public Render service URL, without a trailing slash.
- `PUZZLEFINDER_SUPABASE_URL`: URL of the dedicated Supabase project.
- `PUZZLEFINDER_SUPABASE_ANON_KEY`: that project's public anon/publishable key.

The build fails if any variable is missing, so an incomplete deployment cannot silently connect to another project or appear to work.

## Local frontend build

```powershell
$env:PUZZLEFINDER_API_URL = "http://127.0.0.1:8000"
$env:PUZZLEFINDER_SUPABASE_URL = "<dedicated-project-url>"
$env:PUZZLEFINDER_SUPABASE_ANON_KEY = "<public-anon-key>"
npm run build:frontend
```

Serve `frontend/dist/` with a static file server. For local API development, install `backend/requirements.txt` and run Uvicorn from `backend/`.
