# {{project_name}}

A minimal epigram app with one plain route.

```bash
epigram dev      # http://127.0.0.1:3000
epigram test
```

`app/routes/index.py` serves `GET /`. Add routes with `epigram generate route <path>` and services with
`epigram generate service <Name>`. Use `epigram new <dir> --template chat` for an AI route with a mock model.
When your app imports a package of its own, add it to a `requirements.txt` here; the image installs that file.
