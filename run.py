"""Development entry point:  python run.py

Production runs `waitress-serve run:app` instead (see deploy/), which imports
`app` from here and never executes the block below.
"""
from app import console, create_app

app = create_app()

if __name__ == "__main__":
    from werkzeug.serving import run_simple

    config = app.config["APP_CONFIG"]
    console.ready(f"http://{config.HOST}:{config.PORT}")
    # Werkzeug directly rather than app.run(): Flask's own startup lines
    # ("Serving Flask app", "Debug mode", the python-dotenv tip) repeat what
    # the banner already says, and .env is loaded by app/config.py anyway.
    run_simple(config.HOST, config.PORT, app, threaded=True,
               use_reloader=False, use_debugger=False)
