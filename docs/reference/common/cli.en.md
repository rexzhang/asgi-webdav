# Command Line Interface

## Command Line Interface Args

- Introduced in 0.8
- Last updated in 2.4

```shell
python -m asgi_webdav --help
Usage: asgi-webdav [OPTIONS] [COMMAND] [ARGS]...

  ASGI WebDAV server.

Options:
  -V, --version  Print version info and exit.
  --help         Show this message and exit.

Commands:
  serve    Run the WebDAV server.
  version  Print the version info.
```

```shell
python -m asgi_webdav serve --help
Usage: asgi-webdav serve [OPTIONS]

  Run the WebDAV server.

Options:
  -H, --host TEXT                 Bind socket to this host.  [default:
                                  127.0.0.1]
  -P, --port INTEGER              Bind socket to this port.  [default: 8000]
  -c, --config TEXT               Load configuration from file, support
                                  .toml/.json.
  -u, --user <TEXT TEXT>...       Administrator username/password.
  -r, --root-path TEXT            Mapping provider URI to path '/'.
  --logging-display-datetime / --logging-no-display-datetime
                                  Turn on datetime in logging
  --logging-use-colors / --logging-no-use-colors
                                  Turn on color in logging
  --dev                           Enter Development(for coding) mode, DON'T use
                                  it in production!
  --template-dir TEXT             Path to custom template directory. Falls back
                                  to built-in for missing files.
  --template-failure-policy [fallback|stop]
                                  What to do when custom templates are invalid:
                                  use bundled templates, or stop.
  --help                          Show this message and exit.
```

## Example

```shell
python -m asgi_webdav serve --root-path .
2022-02-26 16:48:41,857 INFO: [asgi_webdav.server] ASGI WebDAV Server(v0.9.1) starting...
2022-02-26 16:48:41,857 INFO: [asgi_webdav.auth] Register User: username, allow:[''], deny:[]
2022-02-26 16:48:41,857 INFO: [asgi_webdav.web_dav] Mapping Prefix: / => file://.
2022-02-26 16:48:42,272 INFO: [asgi_webdav.server] ASGI WebDAV Server running on http://127.0.0.1:8000 (Press CTRL+C to quit)
```

username is `username`, password is `password`, map `.` to `http://localhost:8000`
