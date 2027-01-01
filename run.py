from app import create_app

app = create_app()

if __name__ == "__main__":
    from scripts.start_local import main
    main(app)
