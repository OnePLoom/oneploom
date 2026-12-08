# 외부 자료 고지

## npm cmd-shim

`tests/codex/test_discovery.py`의 Windows 명령 파일 시험 입력은 npm의 [cmd-shim](https://github.com/npm/cmd-shim) 형식을 참고한다. 제품 실행은 명령 파일 본문을 해석하지 않고 공개 package.bin을 사용한다. npm이나 해당 패키지를 제품 의존성으로 설치하지 않으며, 시험 입력을 재배포할 때 아래 고지를 함께 보존한다.

The ISC License

Copyright (c) npm, Inc. and Contributors

Permission to use, copy, modify, and/or distribute this software for any
purpose with or without fee is hereby granted, provided that the above
copyright notice and this permission notice appear in all copies.

THE SOFTWARE IS PROVIDED "AS IS" AND THE AUTHOR DISCLAIMS ALL WARRANTIES
WITH REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED WARRANTIES OF
MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL THE AUTHOR BE LIABLE FOR
ANY SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY DAMAGES
WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER IN AN
ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT OF
OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THIS SOFTWARE.
