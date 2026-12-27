from search import Index, tokenize


def test_word_forms_match():
    assert tokenize("switches branches") == tokenize("switch branch")
    assert tokenize("changed merging committed") == tokenize("change merge commit")


def test_everyday_words_find_tools():
    index = Index({
        "fs.list_directory": ("fs", "List the entries of a directory.", ["path"]),
        "fs.read_file": ("fs", "Read a file.", ["path"]),
        "gh.create_pull_request": ("gh", "Open a pull request.", ["title"]),
    })
    assert index.search("what is in this folder")[0] == "fs.list_directory"
    assert index.search("raise a PR")[0] == "gh.create_pull_request"
    assert index.search("raise a PR", server="fs") == []
