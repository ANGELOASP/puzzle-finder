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

Import this repository and set the project **Root Directory** to `frontend` (keep "Include files outside the root directory" on). Vercel reads `vercel.json` and builds the static site into `frontend/dist`.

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

## Search quality and performance measurements

The app records a search ID, the user's confirmed/rejected candidate ranks, browser request time, and server timings for
queue wait, segmentation, color normalization, ranking, and annotation. Timing data is stored with the existing
`search_events` payload. Per-batch counts and color-normalizer availability are included to check whether batched
results are being scored under different calibration conditions; images and image bytes are not included.

To establish a real-world baseline:

1. Export learning events from the app's learning panel on the device used for the tests.
2. Keep the export private; it includes puzzle and decision metadata.
3. Run `npm run analyze:search -- <learning-export.json>`.

The report measures top-1 accuracy and recall@5 on the first displayed candidate list for searches where a candidate
was eventually confirmed. Continued searches are kept in the same search group but do not turn a later list's rank 1
into a top-1 success for the initial list. Searches with no confirmed candidate are reported separately as unresolved.
It also reports the rejected confident top-1 rate, request latency percentiles, and median server-stage timings.
Compare at least 30-50 labeled searches before changing matching weights; include different lighting, puzzle art,
piece sizes, and camera conditions.
