"""Per-page markup modules for the Belphegor console.

Each module exposes:

- ``TITLE``   - human title used in the document ``<title>``
- ``NAV``     - nav key (must match a key in ``console.layout.NAV_ITEMS``)
- ``BODY``    - page-specific HTML markup
- ``SCRIPTS`` - tuple of static script paths loaded after ``common.js``
"""
