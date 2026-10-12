#include "bfs.c"
static uint64_t field(uint64_t low,uint64_t high,unsigned pos) {
 if(pos==0) return low;
 if(pos<64) return (low>>pos)|(high<<(64-pos));
 return high>>(pos-64);
}
uint64_t bfs_runtime(uint64_t nh0,uint64_t nh1,uint64_t ed0,uint64_t ed1,uint8_t source) {
 node_t nodes[N_NODES]; edge_t edges[N_EDGES]; level_t levels[N_NODES]; uint64_t counts[N_LEVELS];
 for(unsigned i=0;i<8;i++) {
  uint64_t entry=field(nh0,nh1,12*i);
  nodes[i].edge_begin=(entry&63)%33;nodes[i].edge_end=((entry>>6)&63)%33;levels[i]=MAX_LEVEL;
 }
 for(unsigned i=0;i<32;i++) edges[i].dst=field(ed0,ed1,3*i)&7;
 for(unsigned i=0;i<N_LEVELS;i++) counts[i]=0;
 bfs(nodes,edges,source&7,levels,counts);
 uint64_t result=0;
 for(unsigned i=0;i<8;i++) {
  result|=(uint64_t)(levels[i]==MAX_LEVEL?0:levels[i]+1)<<(4*i);
  result|=counts[i]<<(32+4*i);
 }
 return result;
}
