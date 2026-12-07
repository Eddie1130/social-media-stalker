import test from 'node:test';import assert from 'node:assert/strict';
import {PressureController} from '../../src/shared/archive-pressure.mjs';
test('pressure slows background work in steps and recovers with hysteresis',()=>{
 const p=new PressureController();
 // Normal NAS HDD fsync (~600-900ms) no longer triggers backpressure when interactive/event-loop are healthy
 for(let i=0;i<6;i++)p.observe({checkpointP95Ms:900,eventLoopP95Ms:0,oldestInteractiveMs:0});
 assert.equal(p.limits().downloadConcurrency,3);
 assert.equal(p.limits().allowHistoricalDiscovery,true);
 // Sustained >1000ms steps down 3 -> 2 -> 1
 for(let i=0;i<3;i++)p.observe({checkpointP95Ms:1100,eventLoopP95Ms:0,oldestInteractiveMs:0});
 assert.equal(p.limits().downloadConcurrency,2);
 assert.equal(p.limits().allowHistoricalDiscovery,false);
 for(let i=0;i<3;i++)p.observe({checkpointP95Ms:1100,eventLoopP95Ms:0,oldestInteractiveMs:0});
 assert.equal(p.limits().downloadConcurrency,1);
 // Recovery steps back up 1 -> 2 -> 3 when <500ms
 for(let i=0;i<6;i++)p.observe({checkpointP95Ms:400,eventLoopP95Ms:10,oldestInteractiveMs:0});assert.equal(p.limits().downloadConcurrency,2);
 for(let i=0;i<6;i++)p.observe({checkpointP95Ms:400,eventLoopP95Ms:10,oldestInteractiveMs:0});assert.equal(p.limits().downloadConcurrency,3);
});

test('slow event-loop samples protect downloads between fifteen-second health updates', async () => {
 const { PressureSampler } = await import('../../src/shared/archive-pressure.mjs');
 const sampler=new PressureSampler(),controller=new PressureController();
 const local={series:[{name:'event_loop',count:1,last:300}]};
 for(const now of [1000,6000,11000])controller.observe(sampler.observe(local,[],now));
 assert.equal(controller.limits().downloadConcurrency,2);
 for(const now of [16000,21000,26000])controller.observe(sampler.observe(local,[],now));
 assert.equal(controller.limits().downloadConcurrency,1);
 local.series[0]={name:'event_loop',count:2,last:20};
 for(let i=0;i<12;i++)controller.observe(sampler.observe(local,[],31000+i*5000));
 assert.equal(controller.limits().downloadConcurrency,3);
});

test('a single slow startup checkpoint cannot pin all downloaders to one worker', async () => {
 const { PressureSampler } = await import('../../src/shared/archive-pressure.mjs');
 const sample = new PressureSampler(), controller = new PressureController();
 const local = {series:[{name:'settings_commit',dimensions:{outcome:'ok'},count:1,last:1200,recentP95:1200}]};
 for(let i=0;i<20;i++)controller.observe(sample.observe(local, []));
 assert.equal(controller.limits().downloadConcurrency,3);
 for(let i=0;i<3;i++){
  local.series[0].count++;
  controller.observe(sample.observe(local, []));
 }
 assert.equal(controller.limits().downloadConcurrency,2,'sustained fresh slow commits step down first');
 for(let i=0;i<3;i++){
  local.series[0].count++;
  controller.observe(sample.observe(local, []));
 }
 assert.equal(controller.limits().downloadConcurrency,1,'continued slow commits step down to minimum');
 for(let i=0;i<12;i++)controller.observe(sample.observe(local, []));
 assert.equal(controller.limits().downloadConcurrency,3,'idle checkpoints allow recovery');
});
