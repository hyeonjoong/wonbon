# wonbon (원본)

AI 에이전트가 바꾼 모든 파일의 원본을 보관합니다. 셸 명령이나 스크립트가 바꾼 파일도 포함합니다.

에이전트가 스크립트를 실행했는데 그 스크립트가 데이터 파일을 덮어쓰는 일이 있습니다. 그 파일을 Claude가 편집 도구로 먼저 고친 적이 없다면 내장 체크포인트는 이 경우를 되돌리지 못합니다. Claude Code의 [체크포인트 문서](https://code.claude.com/docs/en/checkpointing.md)에 "A file that only Bash commands changed isn't tracked and stays as it is."라고 적혀 있습니다. git은 커밋한 것만 되돌려 주고, 데이터 파일은 커밋하지 않는 경우가 많습니다.

wonbon은 도구 호출 전후로 프로젝트 폴더를 살펴 내용을 프로젝트 바깥에 보관하고, 어떤 호출이 어떤 파일을 만들고 바꾸고 옮기고 지웠는지 적습니다. git이 없어도 되고 docx, xlsx, 이미지 같은 파일도 됩니다.

## 시작하기

```bash
pip install git+https://github.com/hyeonjoong/wonbon
```

프로젝트 폴더에서 실행합니다.

```bash
wonbon connect
```

`connect`는 첫 상태를 보관하고 `.claude/settings.local.json`에 훅을 더합니다. 다른 훅과 설정은 그대로 두고 이전 파일의 사본을 남깁니다. 다음 세션부터 적용됩니다. `wonbon disconnect`는 자기 훅만 뺍니다. 그사이 설정에 다른 변화가 없었으면 파일이 연결 전과 바이트까지 같아집니다.

## 쓰는 법

```bash
wonbon log
```

```
step 5  12-30 18:08:01  Bash: python3 clean.py && echo --- && cat data/measurements.csv
  changed     data/measurements.csv (70 bytes to 61 bytes)
```

- `wonbon diff 5`: 5단계에서 바뀐 내용
- `wonbon restore data/measurements.csv --before 5`: 5단계 직전 내용을 지금 파일 옆에 씁니다. 파일이 없어졌으면 제자리에 씁니다.
- 같은 명령에 `--replace`: 지금 파일을 보관한 다음 바꿉니다. 이것을 되돌리는 명령도 알려 줍니다.
- `wonbon originals`: 이번 세션이 처음 바꾸기 직전의 파일 목록
- `wonbon guard "data/raw/"`: 그대로 있어야 하는 파일. 바뀌면 에이전트에게 바로 알리고 되돌리는 명령을 줍니다. 막지는 않습니다.
- `wonbon status`: 무엇을 보관하고 무엇을 왜 보관하지 않는지
- `wonbon include`, `wonbon allow`: 무시 규칙에 걸린 파일, 비밀로 보이는 파일도 보관

## 알아둘 점

- 프로젝트 폴더 안만 봅니다. `.git`은 보관하지 않습니다.
- 기본 한도는 파일 하나 50 MB, 프로젝트당 2 GB, 파일 50,000개, 30일입니다. 한도 때문에 빠진 것은 세션 시작 때 알립니다.
- `.env`나 개인 키처럼 비밀로 보이는 파일은 허락하기 전에는 내용을 보관하지 않고, 복원하려 하면 그 이유를 알려 줍니다. 이름과 형태로 고르므로 놓치는 것이 있습니다.
- 훅은 60초(세션 시작은 240초)가 지나면 스스로 멈춥니다. 오류나 시간 초과 때는 에이전트에게 아무 말도 하지 않고 `wonbon log`에 `gap`으로 남깁니다.
- 보관함이 차면 오래된 단계부터 지우지만 최근 24시간의 단계는 지우지 않습니다. 이때 새 내용은 보관되지 않고, 그 사실을 알립니다.
- 동시에 실행된 호출은 구분하지 못하고, 함께 열려 있던 단계를 기록에 적습니다.
- 실수를 되돌리는 도구이고 백업이 아닙니다. 셸을 쓰는 에이전트는 보관함도 지울 수 있습니다.
- 속도는 파일 10,000개에서 한 번 살피는 데 100 ms 아래가 목표였지만 이루지 못했습니다. 바쁜 10코어 노트북(부하 약 30)에서 중앙값 139~160 ms였고 그중 약 32 ms는 파이썬 시작 시간입니다. 부하가 더 크면 240~470 ms였습니다. 파일 1,000개는 그 부하에서 약 90~105 ms였습니다. 부하 59~100에서 다시 재니 10,000개는 147~153 ms, 1,000개는 95~98 ms였습니다. 한가한 상태에서는 재지 못했습니다. 호출마다 두 번 살핍니다.

시험 내용과 한계 전체, 비슷한 도구는 [영어 README](https://github.com/hyeonjoong/wonbon/blob/main/README.md)에, 설계 이유는 [기획서](https://github.com/hyeonjoong/wonbon/blob/main/docs/planning.ko.md)에 있습니다. MIT 라이선스.
