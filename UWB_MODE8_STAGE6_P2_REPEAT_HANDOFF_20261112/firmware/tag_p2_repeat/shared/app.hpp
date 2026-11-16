#pragma once
#include "esp32_port.hpp"
#include "record_json.hpp"
#include "uart_fragment.hpp"
#include "transport_guard.hpp"
#include <esp_system.h>
#include <esp_heap_caps.h>
#include <driver/uart.h>
#include <freertos/FreeRTOS.h>
#include <freertos/queue.h>
#include <freertos/task.h>
#include <atomic>
#include <new>
#include <stdlib.h>
#include <Preferences.h>
namespace dual8app {
using namespace dual8;
#include "operational_profile.hpp"
static Esp32Port port;static Config config;
// Two extra tag slots cover transient write/ACK latency at the RF cadence.
// Keep one additional tag slot for ACK delivery stalls without changing RF cadence.
static constexpr unsigned POOL=DUAL8_ANCHOR?3:6;
static constexpr unsigned BASE_POOL=3;
static Record basePool[BASE_POOL];
static Record* extraPool[DUAL8_ANCHOR?1:POOL-BASE_POOL]{};
static Record& recordAt(unsigned i){return i<BASE_POOL?basePool[i]:*extraPool[i-BASE_POOL];}
static QueueHandle_t freeQ=nullptr,outQ=nullptr;
constexpr unsigned wireStride=UART_FRAGMENT_HEADER+UART_FRAGMENT_BYTES;
constexpr unsigned maxRawBytes=DUAL8_ANCHOR?0:4*CIR_BYTES;
constexpr unsigned maxWireData=(24+JSON_MAX+maxRawBytes+UART_FRAGMENT_BYTES-1)/UART_FRAGMENT_BYTES;
constexpr unsigned wireBytes=(maxWireData+uartParityCount(maxWireData))*wireStride+3*UART_FRAGMENT_HEADER;
static_assert(maxWireData<=UART_FRAGMENT_MAX_DATA,"RFB8 fragment capacity");
static uint8_t* uartWire=nullptr;
static uint8_t* uartPackedIq=nullptr;
#if !DUAL8_ANCHOR
static ProbeRepeatCapture* probeRepeatCapture=nullptr;
#endif
struct Out {
 uint8_t index=255;
 bool fragmented=false;
 char text[768]{};
#if !DUAL8_ANCHOR
 struct {
  uint32_t marker=0,boot=0,session=0,txn=0;
  uint64_t rx=0,before=0,after=0,ticks=0;
  uint8_t radio=0;
  bool active=false;
 } sync;
#endif
};
static ReplaySlot cache[POOL]{};
static portMUX_TYPE replayMux=portMUX_INITIALIZER_UNLOCKED;
constexpr uint64_t REPLAY_TIMEOUT_US=1500000;
constexpr unsigned REPLAY_LIMIT=2;
static std::atomic<unsigned> awaitingAck{0},retransmissions{0};
static std::atomic<unsigned> ackQueued{0},ackRetired{0},peakAwaitingAck{0};
static std::atomic<uint32_t> pending{0},drops{0},sent{0},writerMaxUs{0};
static uint32_t boot=0,session=0,txn=0,peerBoot=0,remaining=0,periodMiss=0;static uint64_t nextStart=0;
static uint64_t runExpire=0;static uint32_t targetCount=0;
static bool active=false,hwOk=false;static uint32_t recordSequence=0;
static const char*role(){return DUAL8_ANCHOR?"anchor":"tag";}
static void emit(const char*fmt,...) __attribute__((format(printf,1,2)));
static void emit(const char*fmt,...){
 if(!outQ){return;}
 Out o;o.fragmented=config.stage==6&&config.baud==2000000;va_list a;va_start(a,fmt);int n=vsnprintf(o.text,sizeof o.text,fmt,a);va_end(a);
 if(n<0||size_t(n)>=sizeof o.text){++drops;return;}++pending;if(xQueueSend(outQ,&o,0)!=pdTRUE){--pending;++drops;}
}
static bool allocateUartWire(){
 if(uartWire)return true;
 constexpr unsigned caps=MALLOC_CAP_INTERNAL|MALLOC_CAP_8BIT;
 auto* wire=static_cast<uint8_t*>(heap_caps_malloc(wireBytes,caps));
 if(!wire)return false;
 auto* packed=maxRawBytes?static_cast<uint8_t*>(heap_caps_malloc(maxRawBytes,caps)):nullptr;
 if(maxRawBytes&&!packed){heap_caps_free(wire);return false;}
 uartPackedIq=packed;uartWire=wire;
 return true;
}
static bool prepareUartWire(const Config& next){
 if(next.stage!=6||next.baud!=2000000||allocateUartWire())return true;
 constexpr unsigned caps=MALLOC_CAP_INTERNAL|MALLOC_CAP_8BIT;
 emit("{\"event\":\"ERROR\",\"reason\":\"UART_RECORD_BUFFER_MEMORY\",\"free_heap\":%lu,\"largest_block\":%lu}",
      (unsigned long)heap_caps_get_free_size(caps),(unsigned long)heap_caps_get_largest_free_block(caps));
 return false;
}
// UART0 has no TX ring. Only the writer submits bytes; the command task
// changes baud only when the writer and physical UART are both idle.
struct UartTx {
 uint64_t nextYield=now()+4000;
 static uint64_t now(){return esp_timer_get_time();}
 static int write(const uint8_t* p,size_t n){
  return uart_tx_chars(UART_NUM_0,reinterpret_cast<const char*>(p),n);
 }
 static int idle(){
  const auto result=uart_wait_tx_done(UART_NUM_0,0);
  return result==ESP_OK?1:result==ESP_ERR_TIMEOUT?0:-1;
 }
 void pause(){
  if(now()>=nextYield){vTaskDelay(1);nextYield=now()+4000;}
  else delayMicroseconds(100);
 }
};
static constexpr uint64_t UART_FRAME_US=350000;
static void encodeFragment(uint8_t*h,uint32_t seq,unsigned index,unsigned dataCount,unsigned size,bool data){
 h[0]='R';h[1]='8';h[2]='F';h[3]='6';
 putLE(h+4,seq,4);h[8]=uint8_t(index);h[9]=uint8_t(dataCount);putLE(h+10,size,2);
 uint32_t crc=crcStep(0xffffffff,h,12);
 if(data)crc=crcStep(crc,h+UART_FRAGMENT_HEADER,UART_FRAGMENT_BYTES);
 putLE(h+12,crc^0xffffffff,4);
}
static bool sendFragments(BoundedWire<UartTx>& output,uint32_t seq,const uint8_t*header,const uint8_t*meta,size_t nmeta,const uint8_t*raw,size_t nraw){
 static const UartField field;
 constexpr unsigned stride=wireStride;
 uint8_t* const wire=uartWire;
 if(!wire||nraw>maxRawBytes)return false;
 const size_t packedBytes=nraw?packUartIq(raw,nraw,uartPackedIq):0;
 if(packedBytes){raw=uartPackedIq;nraw=packedBytes;}
 const unsigned bytes=24+nmeta+nraw,dataCount=(bytes+UART_FRAGMENT_BYTES-1)/UART_FRAGMENT_BYTES;
 const unsigned sizeField=bytes|(packedBytes?UART_PACKED_IQ_FLAG:0);
 if(dataCount>maxWireData)return false;
 const unsigned count=dataCount+uartParityCount(dataCount);
 memset(wire,0,count*stride);
 const uint8_t* parts[]={header,meta,raw};
 const size_t lengths[]={24,nmeta,nraw};
 unsigned part=0;size_t offset=0;
 for(unsigned i=0;i<dataCount;++i){
  uint8_t* fragment=wire+i*stride;
  uint8_t* data=fragment+UART_FRAGMENT_HEADER;
  unsigned used=0;
  while(used<UART_FRAGMENT_BYTES&&part<3){
   size_t copy=lengths[part]-offset;
   if(copy>UART_FRAGMENT_BYTES-used)copy=UART_FRAGMENT_BYTES-used;
   if(copy)memcpy(data+used,parts[part]+offset,copy);
   used+=copy;offset+=copy;
   if(offset==lengths[part]){++part;offset=0;}
  }
  for(unsigned j=dataCount;j<count;++j)field.add(wire+j*stride+UART_FRAGMENT_HEADER,data,used,i,j);
  encodeFragment(fragment,seq,i,dataCount,sizeField,true);
 }
 for(unsigned j=dataCount;j<count;++j)encodeFragment(wire+j*stride,seq,j,dataCount,sizeField,true);
 // Submit the whole record to UART once, including the redundant end markers.
 for(unsigned j=0;j<3;++j)encodeFragment(wire+count*stride+j*UART_FRAGMENT_HEADER,seq,UART_FRAGMENT_END,dataCount,sizeField,false);
 return output.send(wire,count*stride+3*UART_FRAGMENT_HEADER);
}
// A failed frame may leave a FIFO tail. Resume on the same UART only
// after observing the transmitter idle within the next frame budget.
static bool uartRecoveryRequired=false;
static WireResult wireAt(uint32_t sequence,uint8_t kind,const char*json,size_t size,const uint8_t*raw,size_t nraw,bool fragmented){
 UartTx uart;
 BoundedWire<UartTx> output(uart,UART_FRAME_US);
 if(uartRecoveryRequired&&output.waitIdle()!=WireResult::Ok)return output.finish();
 uartRecoveryRequired=true;
 uint8_t h[24]{};putLE(h,WIRE_MAGIC,4);h[4]=1;h[5]=kind;putLE(h+6,24,2);putLE(h+8,sequence,4);putLE(h+12,size,4);putLE(h+16,nraw,4);
 uint32_t c=crcStep(0xffffffff,json,size);if(nraw)c=crcStep(c,raw,nraw);putLE(h+20,c^0xffffffff,4);
 if(fragmented){
  if(!sendFragments(output,sequence,h,reinterpret_cast<const uint8_t*>(json),size,raw,nraw)){
   const auto result=output.finish();
   uartRecoveryRequired=result!=WireResult::Ok;
   return result==WireResult::Ok?WireResult::Encoding:result;
  }
 }else{
  if(!output.send(h,24)||!output.send(reinterpret_cast<const uint8_t*>(json),size)||
     (nraw&&!output.send(raw,nraw)))return output.finish();
 }
 const auto result=output.finish();
 uartRecoveryRequired=result!=WireResult::Ok;
 return result;
}
static WireResult wire(uint8_t kind,const char*json,size_t size,const uint8_t*raw,size_t nraw,bool fragmented){
 return wireAt(recordSequence++,kind,json,size,raw,nraw,fragmented);
}
#if !DUAL8_ANCHOR
static WireResult sendSyncTiming(uint32_t sequence,uint32_t marker,uint64_t dispatch){
 // Complete short USB-serial packets, with independent CRCs. The diagnostic
 // token is only accepted with the corresponding full RFB8 marker.
 uint8_t token[3*32]{};
 memcpy(token,"S8T1",4);
 putLE(token+4,sequence,4);
 putLE(token+8,marker,4);
 putLE(token+12,dispatch,8);
 putLE(token+28,crcStep(0xffffffff,token,28)^0xffffffff,4);
 memcpy(token+32,token,32);
 memcpy(token+64,token,32);
 UartTx uart;
 BoundedWire<UartTx> output(uart,UART_FRAME_US);
 output.send(token,sizeof token);
 return output.finish();
}
#endif
static WireResult writeRecord(Record& r,char* json,uint32_t sequence){
 size_t n=0;
 if(!serializeRecord(r,json,JSON_MAX+1,n))return WireResult::Encoding;
 return wireAt(sequence,2,json,n,r.anchor?nullptr:&r.cir[0][0],r.anchor?0:4*CIR_BYTES,
   r.cfg.stage==6&&r.cfg.baud==2000000);
}
static void releaseRecord(uint8_t i){
 if(xQueueSend(freeQ,&i,0)!=pdTRUE)++drops;
}
static void retireReplay(uint8_t i){
 releaseRecord(i);
 --awaitingAck;
}
static void retireAck(uint8_t i){
 ++ackRetired;
 retireReplay(i);
}
static const char* wireError(WireResult result){
 return result==WireResult::Timeout?"UART_FRAME_TIMEOUT":
        result==WireResult::Driver?"UART_DRIVER_ERROR":"SERIALIZE_OVERFLOW";
}
static void writerError(const char* reason,bool fragmented,uint32_t seq,uint32_t txn){
 ++drops;
 // Wait only within the next frame's own budget for any previous FIFO tail.
 // A partial frame remains visible in the raw stream and makes DRAINED fail.
 char event[200];
 const int n=snprintf(event,sizeof event,"{\"event\":\"ERROR\",\"reason\":\"%s\",\"sequence\":%lu,\"txn\":%lu}",
  reason,(unsigned long)seq,(unsigned long)txn);
 if(n>0&&size_t(n)<sizeof event)wire(1,event,size_t(n),nullptr,0,fragmented);
}
static void noticeReplay(const RecordKey& key,bool ack){
 const uint64_t now=esp_timer_get_time();
 int ready=-1;
 portENTER_CRITICAL(&replayMux);
 for(uint8_t i=0;i<POOL;++i){
  auto& slot=cache[i];
  if(!slot.offer(key,ack,now))continue;
  if(ack){
   ++ackQueued;
   if(slot.takeAck())ready=i;
  }
  break;
 }
 portEXIT_CRITICAL(&replayMux);
 // Return an already-sent record immediately; do not wait for the writer to
 // finish an unrelated long CIR record before the RF task can reserve a slot.
 if(ready>=0)retireAck(uint8_t(ready));
}
static void serviceReplay(char* json){
 for(uint8_t i=0;i<POOL;++i){
  auto& slot=cache[i];
  const uint64_t now=esp_timer_get_time();
  portENTER_CRITICAL(&replayMux);
  const auto decision=slot.take(now);
  portEXIT_CRITICAL(&replayMux);
  if(decision==ReplayDecision::None)continue;
  if(decision==ReplayDecision::Ack){retireAck(i);continue;}
  const uint32_t sequence=slot.key.sequence, txn=recordAt(i).txn;
  if(decision==ReplayDecision::Expired){
   writerError("RECORD_ACK_TIMEOUT",true,sequence,txn);
   retireReplay(i);continue;
  }
  const bool exhausted=slot.attempts>=REPLAY_LIMIT;
  const auto result=exhausted?WireResult::Encoding:writeRecord(recordAt(i),json,sequence);
  if(result==WireResult::Ok){
   ++retransmissions;
   portENTER_CRITICAL(&replayMux);
   ++slot.attempts;
   const bool acked=slot.finishReplay();
   portEXIT_CRITICAL(&replayMux);
   if(acked)retireAck(i);
   continue;
  }
  portENTER_CRITICAL(&replayMux);
  const bool alreadyAcked=slot.cancelSend();
  portEXIT_CRITICAL(&replayMux);
  if(!exhausted||!alreadyAcked)
   writerError(exhausted?"RECORD_REPLAY_EXHAUSTED":wireError(result),true,sequence,txn);
  if(alreadyAcked)retireAck(i);else retireReplay(i);
 }
}
static void writer(void*){
 static char json[JSON_MAX+1];Out o;
 for(;;){
  const bool queued=xQueueReceive(outQ,&o,1)==pdTRUE;
  serviceReplay(json);
  if(!queued)continue;
  if(o.index==255){
#if !DUAL8_ANCHOR
   if(o.sync.marker){
    const auto& m=o.sync;
    // Take the lower bound on first-byte dispatch after previous records/replay.
    // Formatting and serial/FEC delay stay inside the host timing interval.
    const uint64_t tx=UartTx::now();
    if(o.fragmented&&!uartRecoveryRequired&&sendSyncTiming(recordSequence,m.marker,tx)!=WireResult::Ok)
     uartRecoveryRequired=true;
    const int n=snprintf(o.text,sizeof o.text,
      "{\"event\":\"SYNC_MARK\",\"role\":\"tag\",\"m\":%lu,\"r\":%u,\"b\":%lu,\"s\":%lu,\"d\":%llu,\"p\":%llu,\"q\":%llu,\"i\":%llu,\"o\":%llu,\"n\":%lu,\"a\":%s}",
      (unsigned long)m.marker,unsigned(m.radio),(unsigned long)m.boot,(unsigned long)m.session,
      (unsigned long long)m.ticks,(unsigned long long)m.before,(unsigned long long)m.after,
      (unsigned long long)m.rx,(unsigned long long)tx,(unsigned long)m.txn,m.active?"true":"false");
    if(n<0||n+24>int(UART_FRAGMENT_BYTES)){++drops;--pending;continue;}
   }
#endif
   if(wire(1,o.text,strlen(o.text),nullptr,0,o.fragmented)!=WireResult::Ok)++drops;
  }else{
   const uint8_t i=o.index;Record& r=recordAt(i);
   const uint32_t started=uint32_t(esp_timer_get_time()),sequence=recordSequence++;
   const bool fragmented=r.cfg.stage==6&&r.cfg.baud==2000000;
   if(fragmented){
    const RecordKey key(boot,r.session,configId(r.cfg),sequence);
    portENTER_CRITICAL(&replayMux);
    cache[i]=ReplaySlot{};
    cache[i].key=key;
    cache[i].occupied=true;
    portEXIT_CRITICAL(&replayMux);
    const unsigned held=++awaitingAck;
    if(held>peakAwaitingAck.load())peakAwaitingAck=held;
   }
   const auto result=writeRecord(r,json,sequence);
   if(result==WireResult::Ok){
    ++sent;
    if(fragmented){
     const uint64_t expires=uint64_t(esp_timer_get_time())+REPLAY_TIMEOUT_US;
     bool acked=false;
     portENTER_CRITICAL(&replayMux);
     cache[i].expires=expires;
     acked=cache[i].takeAck();
     portEXIT_CRITICAL(&replayMux);
     if(acked)retireAck(i);
    }else releaseRecord(i);
   }else{
    const uint32_t txn=r.txn;
    bool acked=false;
    if(fragmented){
     portENTER_CRITICAL(&replayMux);
     acked=cache[i].cancelSend();
     portEXIT_CRITICAL(&replayMux);
    }
    writerError(wireError(result),fragmented,sequence,txn);
    if(acked)retireAck(i);
    else if(fragmented)retireReplay(i);
    else releaseRecord(i);
   }
   const uint32_t elapsed=uint32_t(esp_timer_get_time())-started;
   if(elapsed>writerMaxUs)writerMaxUs=elapsed;
  }
  --pending;
 }
}
static int reserve(){uint8_t i;if(xQueueReceive(freeQ,&i,0)!=pdTRUE){++drops;return -1;}new(&recordAt(i))Record();return i;}
static void submit(uint8_t i){
 const unsigned n=DUAL8_ANCHOR?1:2;for(unsigned j=0;j<n;++j)recordAt(i).cal[j]=port.calibration(j);
 Out o;o.index=i;++pending;if(xQueueSend(outQ,&o,0)!=pdTRUE){--pending;++drops;xQueueSend(freeQ,&i,0);}
}
static void idleAll(){port.idle(0);if(!DUAL8_ANCHOR)port.idle(1);}
static bool number(const char*s,uint32_t&v){
 if(!s||!*s||*s=='-'||*s=='+'){return false;}
 char*end;unsigned long long n=strtoull(s,&end,10);if(*end||n>0xffffffffULL)return false;v=uint32_t(n);return true;
}
static uint32_t drainRequest=0, dropsAtStart=0;
static uint64_t drainDeadline=0;
static bool drainComplete=true, drainClean=true;
static uint32_t sessionFailures(){return drops.load()-dropsAtStart;}
static bool transportQuiet(){
 // Read pending first: the writer publishes replay state before dropping pending.
 const auto queued=pending.load();
 const auto held=awaitingAck.load();
 return writerQuiet(queued,held,!queued&&!held&&UartTx::idle()>0);
}
static bool transportChangeAllowed(){
 return canChangeTransport(active,drainRequest!=0,drainComplete,!active&&transportQuiet());
}
static void emitDrained(uint32_t request,bool ok,const char* reason){
 emit("{\"event\":\"DRAINED\",\"role\":\"%s\",\"boot\":%lu,\"session\":%lu,\"request\":%lu,"
      "\"ok\":%s,\"rf_stopped\":%s,\"pending\":%lu,\"awaiting_ack\":%u,\"failures\":%lu,\"reason\":\"%s\"}",
      role(),(unsigned long)boot,(unsigned long)session,(unsigned long)request,
      ok?"true":"false",active?"false":"true",(unsigned long)pending.load(),awaitingAck.load(),
      (unsigned long)sessionFailures(),reason);
}
static void serviceDrain(){
 if(!drainRequest)return;
 const bool quiet=transportQuiet();
 if(!quiet&&UartTx::now()<drainDeadline)return;
 const uint32_t request=drainRequest;
 drainRequest=0;
 drainComplete=quiet;
 drainClean=quiet&&!sessionFailures();
 emitDrained(request,drainClean,quiet?(drainClean?"OK":"TRANSPORT_FAILURE"):"TIMEOUT");
}
static void hello(uint32_t request=0){emit("{\"event\":\"HELLO\",\"role\":\"%s\",\"firmware\":\"%s\",\"mode\":8,\"wire\":\"RFB8\",\"record_replay\":1,\"drain_protocol\":1,\"silent_baud\":1,\"clock_trace\":%u,\"sync_mark_protocol\":%u,\"session\":%lu,\"hello_request\":%lu,\"record_retransmissions\":%lu,\"hardware_profile\":\"%s\",\"hw_ok\":%s,\"fault_latched\":%s,\"boot\":%lu,\"config_id\":%lu,\"stage\":%u,\"period_us\":%lu,\"baud\":%lu,\"active\":%s,\"wifi_ota\":false,\"cal_default_is_uncalibrated\":true,\"drops\":%lu,\"sent\":%lu,\"period_miss\":%lu,\"writer_max_us\":%lu,\"queue_pool\":%u,\"queue_ack_queued\":%u,\"queue_ack_retired\":%u,\"queue_peak_awaiting_ack\":%u}",role(),firmwareId(DUAL8_ANCHOR),DUAL8_ANCHOR?0U:1U,DUAL8_ANCHOR?0U:2U,(unsigned long)session,(unsigned long)request,(unsigned long)retransmissions.load(),DUAL8_ANCHOR?"esp32-dw1000-anchor-21-22-5":"esp32-dw1000-tag-ab-21-22-17-25-26-27",hwOk?"true":"false",port.faulted()?"true":"false",(unsigned long)boot,(unsigned long)configId(config),config.stage,(unsigned long)config.period_us,(unsigned long)config.baud,active?"true":"false",(unsigned long)drops.load(),(unsigned long)sent.load(),(unsigned long)periodMiss,(unsigned long)writerMaxUs.load(),POOL,ackQueued.load(),ackRetired.load(),peakAwaitingAck.load());}
static void formatFault(uint8_t radio,char (&out)[256]){
 const auto& f=port.registerFault(radio);
 if(!f.check){strcpy(out,"null");return;}
 snprintf(out,sizeof out,"{\"check\":\"%s\",\"reg\":%u,\"offset\":%d,\"bytes\":%u,\"txn\":%ld,\"at_us\":%llu,\"expected\":%llu,\"first\":%llu,\"reread\":%llu,\"reread_2mhz\":%llu}",
          f.check,unsigned(f.reg),f.offset==0xffff?-1:int(f.offset),unsigned(f.bytes),(long)f.txn,
          (unsigned long long)f.at_us,(unsigned long long)f.expected,(unsigned long long)f.first,
          (unsigned long long)f.reread,(unsigned long long)f.reread_2mhz);
}
#if !DUAL8_ANCHOR
static const char* clockInitTrigger="boot";
static const char* const clockStepNames[]={
 "before_reset","reset_released","xti_selected","detector_enabled","trim_written",
 "ldo_loaded","lde_loaded","lde_auto","lde_done","before_final_auto","final_auto","final_settled","pll_calibration_written"
};
static_assert(sizeof clockStepNames/sizeof clockStepNames[0]==DW1000Ng::ClockInitStepCount,"clock step labels");
#endif
static void emitAntennaInit(const char* trigger){
#if !DUAL8_ANCHOR
 clockInitTrigger=trigger;
 const auto& trace=port.antennaInitA();
 const auto& cal=port.calibration(0);
 emit("{\"event\":\"ANT_INIT\",\"role\":\"tag\",\"boot\":%lu,\"radio\":0,\"trigger\":\"%s\",\"spi_hz\":20000000,"
      "\"set_tx\":{\"tx_written\":%u,\"tx_read\":%u,\"rx_written\":%u,\"rx_read\":%u},"
      "\"set_rx\":{\"tx_written\":%u,\"tx_read\":%u,\"rx_written\":%u,\"rx_read\":%u},"
      "\"first_guard\":{\"tx_expected\":%u,\"tx_read\":%u,\"rx_expected\":%u,\"rx_read\":%u}}",
      (unsigned long)boot,trigger,
      unsigned(trace.set_tx.tx_written),unsigned(trace.set_tx.tx_read),unsigned(trace.set_tx.rx_written),unsigned(trace.set_tx.rx_read),
      unsigned(trace.set_rx.tx_written),unsigned(trace.set_rx.tx_read),unsigned(trace.set_rx.rx_written),unsigned(trace.set_rx.rx_read),
      unsigned(cal.tx),unsigned(trace.first_guard.tx),unsigned(cal.rx),unsigned(trace.first_guard.rx));
 for(uint8_t i=0;i<2;++i){
  const auto& vendor=port.vendorInitClock(i);
  const auto& before=port.preAckClock(i);
  const auto& after=port.settledClock(i);
  const auto& configured=port.configuredClock(i);
  const auto& pll_cal=port.clockInitStep(i,DW1000Ng::PllCalibrationWritten);
  emit("{\"event\":\"PLL_INIT\",\"boot\":%lu,\"trigger\":\"%s\",\"radio\":%u,"
       "\"vendor_init\":[%llu,%u,%lu],\"pre_ack\":[%llu,%u,%lu],"
       "\"acknowledged\":%s,\"settled\":[%llu,%u,%lu],\"configured\":[%llu,%u,%lu],"
       "\"sysstat1_command\":%lu,\"sysstat1_pmsc_ctrl0\":%lu}",
       (unsigned long)boot,trigger,i,
       (unsigned long long)vendor.status,vendor.rf_status,(unsigned long)vendor.detector,
       (unsigned long long)before.status,before.rf_status,(unsigned long)before.detector,
       port.startupClockAcknowledged(i)?"true":"false",
       (unsigned long long)after.status,after.rf_status,(unsigned long)after.detector,
       (unsigned long long)configured.status,configured.rf_status,(unsigned long)configured.detector,
       (unsigned long)pll_cal.pll_calibration_command,(unsigned long)pll_cal.pmsc_ctrl0);
 }
#else
 (void)trigger;
#endif
}
static void stop(uint32_t request=0){
#if !DUAL8_ANCHOR
 port.stopClockHistory();
#endif
 active=false;remaining=0;idleAll();
 if(!DUAL8_ANCHOR&&port.faulted()){
  char a[256],b[256];formatFault(0,a);formatFault(1,b);
  emit("{\"event\":\"STOPPED\",\"role\":\"tag\",\"session\":%lu,\"boot\":%lu,\"stop_request\":%lu,\"physical_rf_off_confirmed\":false,\"fault_a\":%s,\"fault_b\":%s}",
       (unsigned long)session,(unsigned long)boot,(unsigned long)request,a,b);
 }else emit("{\"event\":\"STOPPED\",\"role\":\"%s\",\"session\":%lu,\"boot\":%lu,\"stop_request\":%lu,\"physical_rf_off_confirmed\":false}",
            role(),(unsigned long)session,(unsigned long)boot,(unsigned long)request);
}
#if !DUAL8_ANCHOR
// The normal initial or retry POLL gives a conservative next-POLL boundary.
// RX remains armed on both radios throughout these read-only SPI operations.
struct SyncWindow {
 bool valid=false;
 uint8_t pollRadio=0;
 uint64_t nextPollTicks=0;
 bool markerQueued=false;
};
static SyncWindow syncWindow;
struct PendingSync { uint32_t marker=0; uint8_t radio=0; uint64_t received=0; };
static PendingSync pendingSync;
constexpr uint64_t SYNC_RF_MARGIN_TICKS=30000ULL*638976ULL/10ULL;

static void emitSyncRejection(uint32_t marker,uint8_t radio,const char* reason){
 emit("{\"event\":\"SYNC_MARK_REJECT\",\"role\":\"tag\",\"marker\":%lu,\"radio\":%u,\"boot\":%lu,\"session\":%lu,\"reason\":\"%s\"}",
      (unsigned long)marker,unsigned(radio),(unsigned long)boot,(unsigned long)session,reason);
}

static bool trySyncMark(uint32_t marker,uint8_t radio,uint64_t rx,bool timed){
 if(!hwOk||port.faulted()){emitSyncRejection(marker,radio,"HARDWARE");return true;}
 if(drainRequest||((!timed||!active)&&!transportQuiet())){
  if(!timed)emitSyncRejection(marker,radio,"UART_BUSY");
  return !timed;
 }
 uint64_t ticks,before,after;
 if(active){
  // SPI sampling on the RF loop does not require the UART writer to be idle.
  // Limit the extra queued output to one marker per RF gap and reserve slots
  // for measurement/control traffic. The USB bracket includes writer delay.
  if(config.stage!=6||config.baud!=2000000){
   emitSyncRejection(marker,radio,timed?"CONFIG":"NO_SAFE_RF_GAP");return true;
  }
  if(!syncWindow.valid||(timed&&(syncWindow.markerQueued||uxQueueSpacesAvailable(outQ)<3))){
   if(!timed)emitSyncRejection(marker,radio,"NO_SAFE_RF_GAP");
   return !timed;
  }
  if(!port.readSyncClock(syncWindow.pollRadio,ticks,before,after)){
   emitSyncRejection(marker,radio,timed?"SYS_TIME_READBACK":"NO_SAFE_RF_GAP");return true;
  }
  if(signed40(syncWindow.nextPollTicks,ticks)<int64_t(SYNC_RF_MARGIN_TICKS)){
   // Sample only when the next RF exchange has completed and re-armed.
   if(timed)syncWindow.valid=false;
   else emitSyncRejection(marker,radio,"NO_SAFE_RF_GAP");
   return !timed;
  }
 }
 if(!port.readSyncClock(radio,ticks,before,after)){
  emitSyncRejection(marker,radio,"SYS_TIME_READBACK");return true;
 }
 if(!timed){
  emit("{\"event\":\"SYNC_MARK\",\"role\":\"tag\",\"marker\":%lu,\"radio\":%u,\"boot\":%lu,\"session\":%lu,\"sys_time\":%llu,\"esp_before_us\":%llu,\"esp_after_us\":%llu,\"txn\":%lu,\"active\":%s}",
       (unsigned long)marker,unsigned(radio),(unsigned long)boot,(unsigned long)session,
       (unsigned long long)ticks,(unsigned long long)before,(unsigned long long)after,
       (unsigned long)txn,active?"true":"false");
  return true;
 }
 if(active)syncWindow.markerQueued=true;
 Out o;
 o.fragmented=config.stage==6&&config.baud==2000000;
 o.sync={marker,boot,session,txn,rx,before,after,ticks,radio,active};
 ++pending;
 if(xQueueSend(outQ,&o,0)!=pdTRUE){--pending;++drops;}
 return true;
}
static void serviceSyncMark(){
 if(!pendingSync.marker)return;
 if(!active&&pendingSync.received){
  emitSyncRejection(pendingSync.marker,pendingSync.radio,"ACTIVE_WINDOW_ENDED");
  pendingSync={};
  return;
 }
 if(trySyncMark(pendingSync.marker,pendingSync.radio,pendingSync.received,true))pendingSync={};
}
#endif
static void command(char*line,uint64_t rx){
 (void)rx;
 char*save=nullptr;char*w[9]{};unsigned n=0;for(char*p=strtok_r(line," \t\r",&save);p;p=strtok_r(nullptr," \t\r",&save)){if(n==9){emit("{\"event\":\"ERROR\",\"reason\":\"TOO_MANY_TOKENS\"}");return;}w[n++]=p;}if(!n)return;
 if(!strcmp(w[0],"REC_ACK")||!strcmp(w[0],"REC_NACK")){
  uint32_t b,s,seq;
  if(n!=4||!number(w[1],b)||!number(w[2],s)||!number(w[3],seq)||
     b!=boot||!s||s!=session||config.stage!=6||config.baud!=2000000)return;
  // Configuration cannot change while this session has cached records.
  noticeReplay({b,s,configId(config),seq},!strcmp(w[0],"REC_ACK"));
  return;
 }
 if(!strcmp(w[0],"HELLO")||!strcmp(w[0],"STATUS")){
  uint32_t request=0;
  if(n==1||(n==2&&number(w[1],request)&&request))hello(request);
  else emit("{\"event\":\"ERROR\",\"reason\":\"BAD_HELLO_REQUEST\"}");
  return;
 }
 if(!strcmp(w[0],"DRAIN")){
  uint32_t s,b,request;
  if(n!=4||!number(w[1],s)||!number(w[2],b)||!number(w[3],request)||!request){
   emit("{\"event\":\"ERROR\",\"reason\":\"BAD_DRAIN_REQUEST\"}");return;
  }
  if(s!=session||b!=boot){emitDrained(request,false,"DRAIN_IDENTITY");return;}
  if(active){emitDrained(request,false,"RF_ACTIVE");return;}
  if(drainRequest){if(drainRequest!=request)emitDrained(request,false,"DRAIN_BUSY");return;}
  drainRequest=request;drainDeadline=UartTx::now()+5000000;
  return;
 }
 if(!strcmp(w[0],"STOP")){
  uint32_t request=0;
  if(n==1||(n==2&&number(w[1],request)&&request))stop(request);
  else emit("{\"event\":\"ERROR\",\"reason\":\"BAD_STOP_REQUEST\"}");
  return;
 }
 if(!strcmp(w[0],"HELP")){emit("{\"event\":\"HELP\",\"commands\":\"HELLO; SELFTEST; SET STAGE|PERIOD_US|CIR_HZ|VERIFY_CIR value; BAUD 921600|2000000; ANT radio tx rx cal_id sigma_m; START session count; STOP [request]; DRAIN session boot request; RESET%s\"}",DUAL8_ANCHOR?"":"; DEVID 0|1; PLLSTEP radio index; CLOCKTRACE radio offset; SYNC_MARK|SYNC_MARK2 marker A|B");return;}
#if !DUAL8_ANCHOR
 if(!strcmp(w[0],"SYNC_MARK")||!strcmp(w[0],"SYNC_MARK2")){
  uint32_t marker=0;
  if(n!=3||!number(w[1],marker)||!marker||(strcmp(w[2],"A")&&strcmp(w[2],"B"))){
   emitSyncRejection(marker,255,"BAD_ARGUMENT");return;
  }
  const uint8_t radio=uint8_t(w[2][0]=='B');
  const bool timed=!strcmp(w[0],"SYNC_MARK2");
  if(pendingSync.marker){emitSyncRejection(marker,radio,"MARKER_PENDING");return;}
  if(!trySyncMark(marker,radio,rx,timed)){
   if(active)pendingSync={marker,radio,rx};
   else emitSyncRejection(marker,radio,"UART_BUSY");
  }
  return;
 }
#endif
 if(active){emit("{\"event\":\"ERROR\",\"reason\":\"STOP_REQUIRED\"}");return;}
#if !DUAL8_ANCHOR
 if(!strcmp(w[0],"CLOCKTRACE")){
  uint32_t radio,offset;
  if(n!=3||!number(w[1],radio)||radio>=2||!number(w[2],offset)||offset>=ClockHistory::Capacity){
   emit("{\"event\":\"ERROR\",\"reason\":\"BAD_CLOCK_TRACE\"}");return;
  }
  const auto& history=port.clockHistory(uint8_t(radio));
  char rows[440];size_t used=0;rows[0]='\0';
  for(unsigned i=offset;i<history.count()&&i-offset<ClockHistory::Chunk;++i){
   const auto& s=history.at(i);
   const int written=snprintf(rows+used,sizeof(rows)-used,
       "%s[%u,%ld,%llu,%llu,%llu,%u,%llu]",i==offset?"":",",
       unsigned(s.phase),long(s.txn),(unsigned long long)s.esp_before_us,
       (unsigned long long)s.esp_after_us,(unsigned long long)s.status,
       unsigned(s.rf_status),(unsigned long long)s.system_time);
   if(written<0||size_t(written)>=sizeof(rows)-used){
    emit("{\"event\":\"ERROR\",\"reason\":\"CLOCK_TRACE_ENCODING\"}");return;
   }
   used+=size_t(written);
  }
  emit("{\"event\":\"CLOCK_TRACE\",\"boot\":%lu,\"session\":%lu,\"radio\":%lu,"
       "\"offset\":%lu,\"count\":%u,\"clock_fault\":%s,\"fault_radio\":%u,\"samples\":[%s]}",
       (unsigned long)boot,(unsigned long)session,(unsigned long)radio,(unsigned long)offset,
       history.count(),port.clockHistoryFault()?"true":"false",
       unsigned(port.clockHistoryFaultRadio()),rows);
  return;
 }
 if(!strcmp(w[0],"PLLSTEP")){
  uint32_t i,k;
  if(n!=3||!number(w[1],i)||i>=2||!number(w[2],k)||k>=DW1000Ng::ClockInitStepCount){
   emit("{\"event\":\"ERROR\",\"reason\":\"BAD_PLL_STEP\"}");return;
  }
  const auto& s=port.clockInitStep(i,k);
  const auto& ldo=port.clockInitLdo(i);
  emit("{\"event\":\"PLL_INIT_STEP\",\"boot\":%lu,\"trigger\":\"%s\",\"radio\":%u,\"index\":%u,\"step\":\"%s\","
       "\"status\":%llu,\"rf_status\":%u,\"ec_ctrl\":%lu,\"pmsc_ctrl0\":%lu,\"xtal_trim\":%u,\"dev_id\":%lu,"
       "\"ldo_otp\":%lu,\"ldo_before\":%lu,\"ldo_after\":%lu,\"ldo_kicked\":%s,\"sysstat1_command\":%lu}",
       (unsigned long)boot,clockInitTrigger,unsigned(i),unsigned(k),clockStepNames[k],
       (unsigned long long)s.status,unsigned(s.rf_status),(unsigned long)s.ec_ctrl,
       (unsigned long)s.pmsc_ctrl0,unsigned(s.xtal_trim),(unsigned long)s.dev_id,
       (unsigned long)ldo.otp,(unsigned long)ldo.before,(unsigned long)ldo.after,ldo.kicked?"true":"false",(unsigned long)s.pll_calibration_command);
  return;
 }
 if(!strcmp(w[0],"DEVID")){
  uint32_t i;if(n!=2||!number(w[1],i)||i>=2){emit("{\"event\":\"ERROR\",\"reason\":\"BAD_RADIO\"}");return;}
  const uint32_t id=port.readDeviceId(uint8_t(i));
  emit("{\"event\":\"DEVID\",\"role\":\"tag\",\"radio\":%u,\"boot\":%lu,\"spi_hz\":20000000,\"dev_id\":%lu,\"matches\":%s}",
       unsigned(i),(unsigned long)boot,(unsigned long)id,id==0xdeca0130UL?"true":"false");return;
 }
 if(!strcmp(w[0],"RXSTATUS")&&n==2){
  uint32_t i;if(!number(w[1],i)||i>=2){emit("{\"event\":\"ERROR\",\"reason\":\"BAD_RADIO\"}");return;}
  const auto& e=port.rxEvidence[i];
  emit("{\"event\":\"RXSTATUS\",\"role\":\"tag\",\"radio\":%u,\"boot\":%lu,\"session\":%lu,"
       "\"arms\":%lu,\"first_state\":%llu,\"status_or\":%llu,\"last_error_status\":%llu,"
       "\"polls\":%lu,\"probes\":%lu,\"failures\":%lu,\"bad_length\":%lu,\"bad_frame\":%lu,\"last_length\":%u,"
       "\"delay_rechecks\":%lu,\"delay_recovered\":%lu,\"last_ant_rx\":%u,\"fault_status\":%llu,"
       "\"sys_cfg\":%lu,\"chan_ctrl\":%lu,\"tx_fctrl\":%lu,\"drx_tune0b\":%u,\"drx_tune1a\":%u,"
       "\"drx_tune1b\":%u,\"drx_tune2\":%lu,\"lde_repc\":%u}",
       unsigned(i),(unsigned long)boot,(unsigned long)session,(unsigned long)e.arms,
       (unsigned long long)e.first_state,(unsigned long long)e.status_or,(unsigned long long)e.last_error_status,
       (unsigned long)e.polls,(unsigned long)e.probes,(unsigned long)e.failures,(unsigned long)e.bad_length,
       (unsigned long)e.bad_frame,unsigned(e.last_length),(unsigned long)e.delay_rechecks,
       (unsigned long)e.delay_recovered,unsigned(port.last_ant_rx[i]),(unsigned long long)port.fault_status[i],
       (unsigned long)port.rxRegister(i,0x04,0xffff,4),
       (unsigned long)port.rxRegister(i,0x1f,0xffff,4),(unsigned long)port.rxRegister(i,0x08,0xffff,4),
       unsigned(port.rxRegister(i,0x27,2,2)),unsigned(port.rxRegister(i,0x27,4,2)),unsigned(port.rxRegister(i,0x27,6,2)),
       (unsigned long)port.rxRegister(i,0x27,8,4),unsigned(port.rxRegister(i,0x2e,0x2804,2)));
  return;
 }
#endif
 if(!strcmp(w[0],"PROFILE")){
  if(n==2&&!strcmp(w[1],"STATUS")){
   emit("{\"event\":\"PROFILE\",\"status\":\"%s\",\"stage\":%u,\"period_us\":%lu,\"baud\":%lu}",
        profileName(),config.stage,(unsigned long)config.period_us,(unsigned long)config.baud);
   return;
  }
  if(n!=2||(strcmp(w[1],"SAVE")&&strcmp(w[1],"CLEAR"))){
   emit("{\"event\":\"ERROR\",\"reason\":\"PROFILE_USAGE\"}");return;
  }
  if(!transportChangeAllowed()){
   emit("{\"event\":\"ERROR\",\"reason\":\"RECORD_DRAIN_PENDING\"}");return;
  }
#if DUAL8_ANCHOR
  if(opsArchiveEnabled()||WiFi.getMode()!=WIFI_OFF){
   emit("{\"event\":\"ERROR\",\"reason\":\"OPS_PROFILE_LOCK\"}");return;
  }
#endif
  const bool ok=!strcmp(w[1],"SAVE")?profileSave(config):profileClear();
  emit("{\"event\":\"PROFILE\",\"ok\":%s,\"status\":\"%s\"}",
       ok?"true":"false",profileName());return;
 }
 if(!strcmp(w[0],"RESET")&&n==1){
  if(!transportChangeAllowed()){
   emit("{\"event\":\"ERROR\",\"reason\":\"RECORD_DRAIN_PENDING\"}");return;
  }
  idleAll();hwOk=port.initialize();
  if(hwOk&&!drainClean){
   // Retire the failed run identity. Its existing DRAINED failure stays valid.
   session=0;dropsAtStart=drops.load();drainClean=true;
  }
  hello();emitAntennaInit("reset");return;
 }
 if(!strcmp(w[0],"SELFTEST")&&n==1){hwOk=port.selftest();emit("{\"event\":\"SELFTEST\",\"role\":\"%s\",\"pass\":%s,\"faults\":%lu,\"dev_a\":%lu,\"dev_b\":%lu,\"ant_a_tx\":%u,\"ant_a_rx\":%u,\"ant_b_tx\":%u,\"ant_b_rx\":%u}",role(),hwOk?"true":"false",(unsigned long)port.faults,(unsigned long)port.last_dev[0],(unsigned long)port.last_dev[1],port.last_ant_tx[0],port.last_ant_rx[0],port.last_ant_tx[1],port.last_ant_rx[1]);return;}
 if((!strcmp(w[0],"SET")||!strcmp(w[0],"BAUD")||!strcmp(w[0],"START")||
     !strcmp(w[0],"ANT"))&&!transportChangeAllowed()){
  emit("{\"event\":\"ERROR\",\"reason\":\"RECORD_DRAIN_PENDING\"}");return;
 }
 if(!strcmp(w[0],"SET")&&n==3){uint32_t v;if(!number(w[2],v)){emit("{\"event\":\"ERROR\",\"reason\":\"BAD_INTEGER\"}");return;}Config next=config;
  if(!strcmp(w[1],"STAGE")){if(v<1||v>6)return;next.stage=uint8_t(v);}
  else if(!strcmp(w[1],"PERIOD_US"))next.period_us=v;
  else if(!strcmp(w[1],"CIR_HZ"))next.cir_hz=v;
  else if(!strcmp(w[1],"VERIFY_CIR")){if(v>1)return;next.verify_cir=v!=0;}
  else {emit("{\"event\":\"ERROR\",\"reason\":\"UNKNOWN_SET_KEY\"}");return;}
  const char*err=validate(next);if(err){emit("{\"event\":\"ERROR\",\"reason\":\"%s\"}",err);return;}
  if(!prepareUartWire(next))return;
  config=next;port.configure(config);hello();return;
 }
 if(!strcmp(w[0],"BAUD")&&(n==2||(n==3&&!strcmp(w[2],"SILENT")))){uint32_t v;if(!number(w[1],v)||(v!=921600&&v!=2000000)){emit("{\"event\":\"ERROR\",\"reason\":\"BAD_BAUD\"}");return;}Config next=config;next.baud=v;if(validate(next)){emit("{\"event\":\"ERROR\",\"reason\":\"PERIOD_UART_BUDGET\"}");return;}
  if(!prepareUartWire(next))return;
  if(uart_set_baudrate(UART_NUM_0,v)!=ESP_OK){
   emit("{\"event\":\"ERROR\",\"reason\":\"UART_BAUD_FAILED\"}");return;
  }
  config=next;port.configure(config);if(n==2)hello();return;
 }
 if(!strcmp(w[0],"ANT")&&n==6){uint32_t i,tx,rx,id;if(!number(w[1],i)||!number(w[2],tx)||!number(w[3],rx)||!number(w[4],id)||i>=(DUAL8_ANCHOR?1U:2U)||tx>65535||rx>65535){emit("{\"event\":\"ERROR\",\"reason\":\"BAD_CALIBRATION\"}");return;}
  char*e=nullptr;double sigma=NAN;
  if(id||strcmp(w[5],"none")){
   sigma=strtod(w[5],&e);
   if(e==w[5]||*e||!isfinite(sigma)||sigma<=0||sigma>100){emit("{\"event\":\"ERROR\",\"reason\":\"BAD_SIGMA\"}");return;}
  }
  Calibration c;c.tx=uint16_t(tx);c.rx=uint16_t(rx);c.id=id;c.range_sigma_m=sigma;hwOk=port.setCalibration(i,c);hello();return;
 }
 if(!strcmp(w[0],"START")&&n==3){uint32_t s,count;if(!number(w[1],s)||!number(w[2],count)||!s||count<1||count>1000000||config.stage<2||validate(config)||!hwOk||port.faulted()||!drainClean){
   emit("{\"event\":\"ERROR\",\"reason\":\"START_GUARD\"}");return;}
  dropsAtStart=drops.load();
  drainComplete=config.stage!=6||config.baud!=2000000;drainClean=drainComplete;
  session=s;remaining=count;targetCount=count;txn=0;peerBoot=0;periodMiss=0;writerMaxUs=0;nextStart=port.nowUs()+20000;runExpire=port.nowUs()+uint64_t(count)*config.period_us+10000000ULL;active=true;
#if !DUAL8_ANCHOR
  syncWindow=SyncWindow{};
  port.clearRxEvidence();
  port.beginClockHistory(config.stage==6);
#endif
#if !DUAL8_ANCHOR
  StartClockTrace clock;
  const bool armed=port.beginStartClockTrace(clock)&&port.arm(0)&&port.arm(1);
  port.endStartClockTrace();
  if(!armed||!port.checkStartClocks(clock.after_arms)){port.stopClockHistory();active=false;hwOk=false;idleAll();}
  for(uint8_t i=0;i<2;++i){
   const auto& vendor=port.vendorInitClock(i);
   const auto& configured=port.configuredClock(i);
   const auto& pre=clock.before_start[i];
   const auto& rx0=clock.before_rx[i];
   const auto& rx1=clock.after_rx[i];
   const auto& post=clock.after_arms[i];
   emit("{\"event\":\"START_PLL_TRACE\",\"boot\":%lu,\"session\":%lu,\"radio\":%u,"
        "\"vendor_init\":[%llu,%u,%lu],\"configured\":[%llu,%u,%lu],"
        "\"before_start\":[%llu,%u,%lu],\"before_rx\":[%llu,%u,%lu],"
        "\"after_rx\":[%llu,%u,%lu],\"after_arms\":[%llu,%u,%lu]}",
        (unsigned long)boot,(unsigned long)session,i,
        (unsigned long long)vendor.status,vendor.rf_status,(unsigned long)vendor.detector,
        (unsigned long long)configured.status,configured.rf_status,(unsigned long)configured.detector,
        (unsigned long long)pre.status,pre.rf_status,(unsigned long)pre.detector,
        (unsigned long long)rx0.status,rx0.rf_status,(unsigned long)rx0.detector,
        (unsigned long long)rx1.status,rx1.rf_status,(unsigned long)rx1.detector,
        (unsigned long long)post.status,post.rf_status,(unsigned long)post.detector);
  }
#endif
  hello();return;
 }
 emit("{\"event\":\"ERROR\",\"reason\":\"UNKNOWN_COMMAND\"}");
}
#if !DUAL8_ANCHOR
struct CommandLine {
 char text[192]{};
 uint64_t rx=0;
 bool overflow=false;
};
static QueueHandle_t commandQ=nullptr;
static std::atomic<bool> commandOverflow{false};
static void receiveCommands(void*){
 CommandLine line;
 size_t n=0;
 for(;;){
  uint8_t c;
  if(uart_read_bytes(UART_NUM_0,&c,1,pdMS_TO_TICKS(10))!=1)continue;
  do{
   if(c=='\n'){
    line.rx=UartTx::now();
    line.text[n]=0;
    if(xQueueSend(commandQ,&line,0)!=pdTRUE)commandOverflow.store(true);
    n=0;line.overflow=false;
   }else if(c!='\r'){
    if(n+1<sizeof line.text)line.text[n++]=char(c);else line.overflow=true;
   }
  }while(uart_read_bytes(UART_NUM_0,&c,1,0)==1);
 }
}
#endif
static void service(){
#if !DUAL8_ANCHOR
 if(commandOverflow.exchange(false)){++drops;emit("{\"event\":\"ERROR\",\"reason\":\"COMMAND_QUEUE_FULL\"}");}
 CommandLine line;
 for(unsigned i=0;i<12&&xQueueReceive(commandQ,&line,0)==pdTRUE;++i){
  if(line.overflow)emit("{\"event\":\"ERROR\",\"reason\":\"COMMAND_TOO_LONG\"}");
  else command(line.text,line.rx);
 }
#else
 static char b[192];static size_t n=0;static bool overflow=false;
 uint8_t incoming[192];
 const int count=uart_read_bytes(UART_NUM_0,incoming,sizeof incoming,0);
 for(int i=0;i<count;++i){
  const char c=char(incoming[i]);
  if(c=='\n'){
   if(!overflow){b[n]=0;command(b,0);}else emit("{\"event\":\"ERROR\",\"reason\":\"COMMAND_TOO_LONG\"}");
   n=0;overflow=false;
  }else if(c!='\r'){
   if(n+1<sizeof b)b[n++]=c;else overflow=true;
  }
 }
#endif
}
static void setup(){
 Serial.setRxBufferSize(2048);Serial.setTxBufferSize(0);Serial.begin(config.baud);delay(300);
 // Reserve the transport buffers before creating the smaller queues and tasks.
 allocateUartWire();
 // No profile => the diagnostic 921600-baud startup behavior is preserved.
 // A damaged profile fails closed to diagnostics; never auto-start RF.
 freeQ=xQueueCreate(POOL,sizeof(uint8_t));outQ=xQueueCreate(12,sizeof(Out));
 if(!freeQ||!outQ){Serial.println("FATAL_QUEUE");while(true)delay(1000);}
 // Allocate the extra records before RF starts. The ESP32 static DRAM
 // segment cannot hold the full tag record pool.
 for(unsigned i=BASE_POOL;i<POOL;++i){
  auto*& slot=extraPool[i-BASE_POOL];
  slot=new(std::nothrow) Record();
  if(!slot){Serial.println("FATAL_RECORD_POOL");while(true)delay(1000);}
 }
#if !DUAL8_ANCHOR
 probeRepeatCapture=new(std::nothrow) ProbeRepeatCapture;
 if(!probeRepeatCapture){Serial.println("FATAL_PROBE_REPEAT_SCRATCH");while(true)delay(1000);}
#endif
 for(uint8_t i=0;i<POOL;++i)xQueueSend(freeQ,&i,0);
 if(xTaskCreatePinnedToCore(writer,"dual8_writer",8192,nullptr,1,nullptr,0)!=pdPASS){Serial.println("FATAL_WRITER");while(true)delay(1000);}
#if !DUAL8_ANCHOR
 commandQ=xQueueCreate(12,sizeof(CommandLine));
 if(!commandQ||xTaskCreatePinnedToCore(receiveCommands,"dual8_uart_rx",2048,nullptr,3,nullptr,0)!=pdPASS){
  Serial.println("FATAL_COMMAND_READER");while(true)delay(1000);
 }
#endif
 Config desired=config;
 profileStatus=profileLoad(desired);
 if(profileStatus==ProfileStatus::Valid){
  if(prepareUartWire(desired)&&uart_set_baudrate(UART_NUM_0,desired.baud)==ESP_OK)config=desired;
  // Prepare the R8F6 writer while the UART is still at its diagnostic baud.
  else profileStatus=ProfileStatus::Corrupt;
 }
 boot=esp_random();if(!boot)boot=1;port.configure(config);hwOk=port.initialize();hello();emitAntennaInit("boot");
}
static void loop(){
 service();serviceDrain();
#if !DUAL8_ANCHOR
 serviceSyncMark();
#endif
 if(!active){delay(1);return;}
 if(port.nowUs()>runExpire){
#if DUAL8_ANCHOR
  emit("{\"event\":\"SESSION_DEADLINE\"}");
#else
  emit("{\"event\":\"SESSION_DEADLINE\",\"role\":\"tag\",\"boot\":%lu,\"session\":%lu,\"next_txn\":%lu,\"target\":%lu,\"polls_a\":%lu,\"polls_b\":%lu}",
       (unsigned long)boot,(unsigned long)session,(unsigned long)txn,(unsigned long)targetCount,
       (unsigned long)port.rxEvidence[0].polls,(unsigned long)port.rxEvidence[1].polls);
#endif
  stop();return;
 }
#if DUAL8_ANCHOR
 if(port.nowUs()<nextStart){port.relax();return;}
 int idx=reserve();
 if(idx<0){nextStart=port.nowUs()+config.period_us;emit("{\"event\":\"BACKPRESSURE_NO_RF\"}");return;}
 runAnchor(port,config,session,txn++,boot,peerBoot,recordAt(idx));if(recordAt(idx).peer_boot)peerBoot=recordAt(idx).peer_boot;submit(uint8_t(idx));
 nextStart+=config.period_us;if(port.nowUs()>=nextStart){++periodMiss;nextStart=port.nowUs()+config.period_us;}
 if(--remaining==0)stop();
#else
 for(uint8_t i=0;i<2;++i){Frame f;Rx o;const int rc=port.receive(i,f,o);
  if(rc==1){
   if(f.type==Type::Poll&&!isProbe1RepeatPoll(f)&&f.session==session&&f.config==configId(config)&&f.stage==config.stage&&f.txn>=txn&&f.txn<targetCount&&(!peerBoot||peerBoot==f.boot)&&(!isRetryPoll(f)||!f.peer_boot||f.peer_boot==boot)){
    syncWindow.valid=false;
    peerBoot=f.boot;txn=f.txn+1;int idx=reserve();if(idx<0){
     const unsigned held=awaitingAck.load(),queued=ackQueued.load(),retired=ackRetired.load();
     const uint32_t backlog=pending.load();
     idleAll();
     emit("{\"event\":\"BACKPRESSURE_DROP_POLL\",\"txn\":%lu,\"pool\":%u,\"awaiting_ack\":%u,\"writer_pending\":%lu,\"ack_queued\":%u,\"ack_retired\":%u}",
          (unsigned long)f.txn,POOL,held,(unsigned long)backlog,queued,retired);
    }
    else {
     if(config.stage==6)port.beginRegisterTrace(f.txn);
     runTag(port,config,boot,i,f,o,recordAt(idx),probeRepeatCapture);
     if(config.stage==6)port.finishRegisterTrace(recordAt(idx));
     const uint64_t nextPoll=(o.hw+usTicks(config.period_us-(isRetryPoll(f)?config.probe1DelayUs():0)))&MASK40;
     if(config.stage==6&&!port.faulted()&&signed40(port.system(i),nextPoll)>=0)++periodMiss;
     if(config.stage==6&&recordAt(idx).complete&&!port.faulted())syncWindow={true,i,nextPoll};
     submit(uint8_t(idx));
    }
    remaining=targetCount-txn;if(remaining==0){stop();break;}if(port.faulted()){active=false;hwOk=false;idleAll();break;}
    if(!port.arm(0)||!port.arm(1)){active=false;hwOk=false;idleAll();}break;
   }else if(!port.arm(i)){active=false;hwOk=false;idleAll();break;}
  }else if(rc==-1){if(!port.arm(i)){active=false;hwOk=false;idleAll();break;}}
  else if(rc==-2){active=false;hwOk=false;idleAll();break;}
 }
#endif
 if(port.faulted()){
#if !DUAL8_ANCHOR
  port.stopClockHistory();
#endif
  active=false;hwOk=false;idleAll();
  char a[256],b[256];formatFault(0,a);formatFault(1,b);
  emit("{\"event\":\"HARDWARE_FAULT_LATCHED\",\"session\":%lu,\"boot\":%lu,\"next_txn\":%lu,\"status_a\":%llu,\"status_b\":%llu,\"fault_a\":%s,\"fault_b\":%s}",
       (unsigned long)session,(unsigned long)boot,(unsigned long)txn,
       (unsigned long long)port.fault_status[0],(unsigned long long)port.fault_status[1],a,b);
 }
 port.relax();
}
} // namespace dual8app
void setup(){dual8app::setup();}
void loop(){dual8app::loop();}
