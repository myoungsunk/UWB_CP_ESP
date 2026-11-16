# G8 저장 및 TCP 재시도 검증

Stage 6 정지 시험에서 200 ms 주기와 2 Mbps UART로 지점당 32거래씩 10지점을 수집했습니다. 경로 ID는 `3569335779`입니다. 약 0.8 m 배치에서 사용한 임시 보정 설정은 [calibration_stop01_temporary.json](calibration_stop01_temporary.json)에 있습니다.

| 실기 판정 | 결과 |
| --- | ---: |
| 앵커·태그 원본 대조 | 320/320 |
| P1 및 P2 공통 지연축·전력 그리드 | 각각 320/320 |
| ACKFILE_OK | 10/10 |
| 슬롯 부족으로 인한 거부 / A·B POLL 누락 / 주기 초과 | 각각 0건 |
| RFB8 거래 누락 / TCP 재시도 | 각각 0건 |
| USB에서 Pi 내부 ext4로 복사한 태그 파일의 SHA-256 일치 | 30/30 |

[PC 검증 결과](g8_calibrated_01_verdict.json) · [Pi 검증 결과](g8_pi_verdict.json) · [지점별 원본과 수집 영수증](g8_calibrated_01/) · [Pi 원본 SHA-256](g8_calibrated_01_pi_sha256.txt) · [USB·ext4 대조](g8_usb_ext4_readback.json)

## STOP05 회귀시험

기존 STOP05 세션 `2449506072`에서 12·14·19번 거래의 저장 그룹이 각각 3.543 s, 0.717 s, 0.446 s 지연됐습니다. 실기에서 앵커 32건과 태그 21건이 보존됐습니다. 재현기는 동일한 지연과 기존 9슬롯 조건을 적용하고 기록된 별도 32거래 RFB8을 입력으로 사용합니다. Pi 내부 ext4 저장 경로에서 22/32와 POLL 누락 10건이 재현됐습니다. 별도 USB 디스크에 먼저 저장했을 때는 32/32, POLL 누락 0건이었고 Pi 내부 ext4 사본의 SHA-256도 일치했습니다.

[실패 세션 원본](stop05_original/) · [32거래 입력](stop05_replay_input/tag.rfb8) · [회귀시험 결과](stop05_delay_replay_receipt.json) · [당시 호스트 회귀시험 로그](host_regression.log)

Linux에서 재현하려면 PySerial과 서로 다른 물리 디스크에 있는 내부 ext4 및 USB 경로가 필요합니다. USB 경로는 이미 마운트되어 있어야 하고, 내부 ext4의 출력 경로와 같은 이름의 USB 하위 폴더는 비어 있어야 합니다. 재현기에서 참조하는 호스트 모듈 경로를 저장소 구조에 맞췄습니다. 원래 실행한 재현기의 SHA-256은 `8176f7c7c74ca8b63fa29767b265f254f5452e5d477c5b34f0925627521d3c63`입니다.

```bash
python replay_stop05_storage.py \
  /path/on/internal-ext4/stop05-replay \
  /path/on/usb-disk \
  stop05_original/operational_receipt.json \
  stop05_replay_input/tag.rfb8
sha256sum -c SHA256SUMS
```

## 통합 코드와 실기 구성

- 수집기와 경로 실행기는 `--tag-durable-spool`로 독립 USB 디스크를 사용합니다. 태그 레코드의 `fsync` 완료 뒤에만 `REC_ACK`를 보냅니다. Pi 내부 ext4 복사본과 앵커 원본을 대조한 뒤 `ACKFILE`을 승인합니다.
- 앵커 파일 GET이 전송 오류로 중단되면 새 TCP 연결에서 인증과 저장 원본의 식별값을 확인합니다. 최대 6회까지 GET을 시도하고, 먼저 수신한 바이트와 재수신한 원본의 접두부를 비교합니다. 실기 G8에서는 10지점 모두 첫 GET이 성공했습니다. 중단과 재시도 동작은 STOP07·08 장애 주입 호스트 시험에서 검사합니다.
- 실기는 기존 앵커 이미지 `94bd9f0cde8ad6c5fa3d093c559b275c0431961ccedf466065a361f8e029589c`와 9슬롯 태그 이미지 `d919fbf3064f0e6463a3290ff266665658b3f59eb6773998343cf453f963f8b2`로 수행했습니다. 실기에 사용한 Python 파일 해시는 아래에 기록했습니다. PR 통합 시 소켓 오류 분류 변경에 맞춰 START ACK 전송이 불확실할 때의 기존 동작과 경로 실행기의 오류 처리를 유지하고 호스트 회귀시험으로 확인했습니다.

[실기 소스·빌드 식별자](source_inputs.json) · [TCP 재시도 회귀시험](../../tests/test_stored_archive_retry.py)

