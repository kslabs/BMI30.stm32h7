"""Exercise the actual POT1 EP0 and foreground SPI handlers on a simulated MCP4261."""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import uuid

ROOT = Path(__file__).resolve().parents[1]
main = (ROOT / 'Core/Src/main.c').read_text(encoding='utf-8')
setup = (ROOT / 'USB_DEVICE/App/usbd_cdc_custom.c').read_text(encoding='utf-8')
driver = main[main.index('static uint8_t mcp4261_transfer('):main.index('static uint8_t miso_follows_pulldown(')]
branch = setup.split('} else if (req->bRequest == VND_CMD_DIGIPOT) {', 1)[1].split('} else if', 1)[0]
header = (ROOT / 'USB_DEVICE/App/usb_vendor_app.h').read_text(encoding='utf-8')
assert '#define VND_CMD_DIGIPOT           0x55u' in header and main.count('bmi30_digipot_service();') == 1

mock = r'''
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#define CHECK(x) do { if (!(x)) { fprintf(stderr,"line %d: %s\n",__LINE__,#x); exit(1); } }while(0)
#define BMI30_DIGIPOT_STATUS_SIZE 12
#define BMI30_BOARD_V11 2
#define MCP4261_SPI_NSS_GPIO_Port 1
#define MCP4261_SPI_NSS_Pin 15
#define GPIO_PIN_RESET 0
#define GPIO_PIN_SET 1
#define HAL_OK 0
#define USBD_OK 0
#define USBD_FAIL 1
typedef int HAL_StatusTypeDef;
static unsigned board_revision=2,cs=1,hspi1,irq,xfers,writes,drop,fail,corrupt_other,cmderr;
static uint16_t reg[6]={157,181,128,128,0x1ff,0x1e0};
static uint8_t pkt[12];
static int bmi30_board_revision(void){return board_revision;}
static unsigned __get_PRIMASK(void){return irq;}
static void __disable_irq(void){irq=1;}
static void __set_PRIMASK(unsigned v){irq=v;}
static void HAL_GPIO_WritePin(unsigned port,unsigned pin,unsigned val){
    CHECK(pin==15 && port==1 && cs!=val);cs=val;
}
static HAL_StatusTypeDef HAL_SPI_TransmitReceive(unsigned *h,uint8_t *tx,uint8_t *rx,unsigned size,unsigned timeout){
    CHECK(h==&hspi1 && cs==0 && size==2 && timeout==4 && !irq);xfers++;
    if(fail)return 1;
    unsigned addr=tx[0]>>4,op=(tx[0]>>2)&3;
    uint16_t result=cmderr?0:0xfe00;
    if(op==3){CHECK(addr==0 || addr==1 || addr==4 || addr==5);result|=reg[addr];}
    else {
        CHECK(op==0 && addr<2);
        unsigned value=((tx[0]&1)<<8)|tx[1]; CHECK(value<=256);writes++;
        if(!drop)reg[addr]=value;
        if(corrupt_other)reg[addr^1]++;
    }
    rx[0]=result>>8;rx[1]=result;return 0;
}
static void USBD_CtlSendData(void *p,uint8_t *buf,unsigned n){CHECK(p==NULL && n==12);memcpy(pkt,buf,n);}
#define USBD_CtlSendStatus(x) ((void)0)
#define USBD_CtlError(x,y) ((void)0)
typedef struct {uint8_t bmRequest;uint16_t wValue,wIndex,wLength;} Setup;
'''
tests = r'''
static unsigned ctrl(unsigned bm,unsigned value,unsigned token,unsigned n){
    Setup r={bm,value,token,n},*req=&r;void *pdev=NULL;
    EP0_BRANCH
}
static unsigned word(unsigned i){return pkt[i]|((unsigned)pkt[i+1]<<8);}
static void status(unsigned state,unsigned token,unsigned w0,unsigned w1){
    CHECK(ctrl(0xc0,0,0,12)==0 && !memcmp(pkt,"POT1",4) && pkt[4]==1);
    if(pkt[5]!=state)fprintf(stderr,"token %u expected %u observed %u\n",token,state,pkt[5]);
    CHECK(pkt[5]==state);
    CHECK(word(6)==token && word(8)==w0 && word(10)==w1);
}
int main(void){
    status(0,0,65535,65535);CHECK(xfers==0);
    for(unsigned b=0;b<2;b++){board_revision=b;CHECK(ctrl(0x40,99,1,0) && ctrl(0xc0,0,0,12));}
    board_revision=2;
    CHECK(ctrl(0x41,50,1,0) && ctrl(0x40,50,1,2) && ctrl(0x40,50,0,0));
    CHECK(ctrl(0xc0,0,1,12) && ctrl(0xc0,0,0,11) && ctrl(0xc0,1,0,12) && ctrl(0xc1,0,0,12));
    for(unsigned v=0;v<=65535;v++){
        if(v>256 && !(v>=512 && v<=768) && v!=0x8000)CHECK(ctrl(0x40,v,1,0));
    }
    CHECK(xfers==0 && ctrl(0x40,0x8000,7,0)==0);
    CHECK(ctrl(0x40,0x8000,7,0)==0 && ctrl(0x40,0x8000,8,0) && ctrl(0x40,3,7,0));
    status(1,7,65535,65535);CHECK(xfers==0);
    bmi30_digipot_service();status(2,7,157,181);CHECK(xfers==4 && writes==0);
    for(unsigned w=0;w<2;w++)for(unsigned code=0;code<=256;code++){
        unsigned token=1+w*257+code,other=reg[w^1];
        CHECK(ctrl(0x40,(w<<9)|code,token,0)==0);bmi30_digipot_service();
        status(2,token,reg[0],reg[1]);CHECK(reg[w]==code && reg[w^1]==other);
    }
    unsigned nw=writes;CHECK(ctrl(0x40,768,600,0)==0);bmi30_digipot_service();
    status(2,600,256,256);CHECK(writes==nw);
    fail=1;CHECK(ctrl(0x40,99,601,0)==0);bmi30_digipot_service();status(3,601,65535,65535);CHECK(cs==1);
    fail=0;cmderr=1;CHECK(ctrl(0x40,99,602,0)==0);bmi30_digipot_service();status(3,602,65535,65535);
    cmderr=0;drop=1;CHECK(ctrl(0x40,99,603,0)==0);bmi30_digipot_service();status(4,603,65535,65535);
    drop=0;corrupt_other=1;reg[1]=127;CHECK(ctrl(0x40,99,604,0)==0);bmi30_digipot_service();status(4,604,65535,65535);
    CHECK(reg[2]==128 && reg[3]==128 && reg[4]==511 && reg[5]==480);
    puts("POT1 passed: both 257-step channels, recipient/format/board checks, hardware readback, retries and failures");
    return 0;
}
'''


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cc', default=os.environ.get('CC') or shutil.which('cc') or shutil.which('gcc'))
    cc = parser.parse_args().cc
    if not cc:
        parser.error('Supply a native C compiler with --cc')
    scratch = ROOT / '.tmp' / ('digipot-test-' + uuid.uuid4().hex)
    scratch.mkdir(parents=True)
    source, exe = scratch / 'test.c', scratch / 'test.exe'
    try:
        source.write_text(mock + driver + tests.replace('EP0_BRANCH', branch), encoding='utf-8')
        subprocess.run([cc, '-o', str(exe), str(source)], check=True)
        subprocess.run([str(exe)], check=True)
    finally:
        exe.unlink(missing_ok=True)
        source.unlink(missing_ok=True)
        scratch.rmdir()
