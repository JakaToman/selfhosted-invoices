from threading import RLock


# PDFium ni thread-safe niti pri delu z različnimi dokumenti. Vse klice iz
# background analize in HTTP predogleda zato varuje ista procesna ključavnica.
PDFIUM_LOCK = RLock()


def close_pdfium_object(value) -> None:
    close = getattr(value, "close", None)
    if callable(close):
        close()
