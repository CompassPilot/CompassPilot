#include "car.h"

namespace {
#define DIM 9
#define EDIM 9
#define MEDIM 9
typedef void (*Hfun)(double *, double *, double *);

double mass;

void set_mass(double x){ mass = x;}

double rotational_inertia;

void set_rotational_inertia(double x){ rotational_inertia = x;}

double center_to_front;

void set_center_to_front(double x){ center_to_front = x;}

double center_to_rear;

void set_center_to_rear(double x){ center_to_rear = x;}

double stiffness_front;

void set_stiffness_front(double x){ stiffness_front = x;}

double stiffness_rear;

void set_stiffness_rear(double x){ stiffness_rear = x;}
const static double MAHA_THRESH_25 = 3.8414588206941227;
const static double MAHA_THRESH_24 = 5.991464547107981;
const static double MAHA_THRESH_30 = 3.8414588206941227;
const static double MAHA_THRESH_26 = 3.8414588206941227;
const static double MAHA_THRESH_27 = 3.8414588206941227;
const static double MAHA_THRESH_29 = 3.8414588206941227;
const static double MAHA_THRESH_28 = 3.8414588206941227;
const static double MAHA_THRESH_31 = 3.8414588206941227;

/******************************************************************************
 *                      Code generated with SymPy 1.14.0                      *
 *                                                                            *
 *              See http://www.sympy.org/ for more information.               *
 *                                                                            *
 *                         This file is part of 'ekf'                         *
 ******************************************************************************/
void err_fun(double *nom_x, double *delta_x, double *out_8201292185101526311) {
   out_8201292185101526311[0] = delta_x[0] + nom_x[0];
   out_8201292185101526311[1] = delta_x[1] + nom_x[1];
   out_8201292185101526311[2] = delta_x[2] + nom_x[2];
   out_8201292185101526311[3] = delta_x[3] + nom_x[3];
   out_8201292185101526311[4] = delta_x[4] + nom_x[4];
   out_8201292185101526311[5] = delta_x[5] + nom_x[5];
   out_8201292185101526311[6] = delta_x[6] + nom_x[6];
   out_8201292185101526311[7] = delta_x[7] + nom_x[7];
   out_8201292185101526311[8] = delta_x[8] + nom_x[8];
}
void inv_err_fun(double *nom_x, double *true_x, double *out_1905429883050947519) {
   out_1905429883050947519[0] = -nom_x[0] + true_x[0];
   out_1905429883050947519[1] = -nom_x[1] + true_x[1];
   out_1905429883050947519[2] = -nom_x[2] + true_x[2];
   out_1905429883050947519[3] = -nom_x[3] + true_x[3];
   out_1905429883050947519[4] = -nom_x[4] + true_x[4];
   out_1905429883050947519[5] = -nom_x[5] + true_x[5];
   out_1905429883050947519[6] = -nom_x[6] + true_x[6];
   out_1905429883050947519[7] = -nom_x[7] + true_x[7];
   out_1905429883050947519[8] = -nom_x[8] + true_x[8];
}
void H_mod_fun(double *state, double *out_1328488639911370205) {
   out_1328488639911370205[0] = 1.0;
   out_1328488639911370205[1] = 0.0;
   out_1328488639911370205[2] = 0.0;
   out_1328488639911370205[3] = 0.0;
   out_1328488639911370205[4] = 0.0;
   out_1328488639911370205[5] = 0.0;
   out_1328488639911370205[6] = 0.0;
   out_1328488639911370205[7] = 0.0;
   out_1328488639911370205[8] = 0.0;
   out_1328488639911370205[9] = 0.0;
   out_1328488639911370205[10] = 1.0;
   out_1328488639911370205[11] = 0.0;
   out_1328488639911370205[12] = 0.0;
   out_1328488639911370205[13] = 0.0;
   out_1328488639911370205[14] = 0.0;
   out_1328488639911370205[15] = 0.0;
   out_1328488639911370205[16] = 0.0;
   out_1328488639911370205[17] = 0.0;
   out_1328488639911370205[18] = 0.0;
   out_1328488639911370205[19] = 0.0;
   out_1328488639911370205[20] = 1.0;
   out_1328488639911370205[21] = 0.0;
   out_1328488639911370205[22] = 0.0;
   out_1328488639911370205[23] = 0.0;
   out_1328488639911370205[24] = 0.0;
   out_1328488639911370205[25] = 0.0;
   out_1328488639911370205[26] = 0.0;
   out_1328488639911370205[27] = 0.0;
   out_1328488639911370205[28] = 0.0;
   out_1328488639911370205[29] = 0.0;
   out_1328488639911370205[30] = 1.0;
   out_1328488639911370205[31] = 0.0;
   out_1328488639911370205[32] = 0.0;
   out_1328488639911370205[33] = 0.0;
   out_1328488639911370205[34] = 0.0;
   out_1328488639911370205[35] = 0.0;
   out_1328488639911370205[36] = 0.0;
   out_1328488639911370205[37] = 0.0;
   out_1328488639911370205[38] = 0.0;
   out_1328488639911370205[39] = 0.0;
   out_1328488639911370205[40] = 1.0;
   out_1328488639911370205[41] = 0.0;
   out_1328488639911370205[42] = 0.0;
   out_1328488639911370205[43] = 0.0;
   out_1328488639911370205[44] = 0.0;
   out_1328488639911370205[45] = 0.0;
   out_1328488639911370205[46] = 0.0;
   out_1328488639911370205[47] = 0.0;
   out_1328488639911370205[48] = 0.0;
   out_1328488639911370205[49] = 0.0;
   out_1328488639911370205[50] = 1.0;
   out_1328488639911370205[51] = 0.0;
   out_1328488639911370205[52] = 0.0;
   out_1328488639911370205[53] = 0.0;
   out_1328488639911370205[54] = 0.0;
   out_1328488639911370205[55] = 0.0;
   out_1328488639911370205[56] = 0.0;
   out_1328488639911370205[57] = 0.0;
   out_1328488639911370205[58] = 0.0;
   out_1328488639911370205[59] = 0.0;
   out_1328488639911370205[60] = 1.0;
   out_1328488639911370205[61] = 0.0;
   out_1328488639911370205[62] = 0.0;
   out_1328488639911370205[63] = 0.0;
   out_1328488639911370205[64] = 0.0;
   out_1328488639911370205[65] = 0.0;
   out_1328488639911370205[66] = 0.0;
   out_1328488639911370205[67] = 0.0;
   out_1328488639911370205[68] = 0.0;
   out_1328488639911370205[69] = 0.0;
   out_1328488639911370205[70] = 1.0;
   out_1328488639911370205[71] = 0.0;
   out_1328488639911370205[72] = 0.0;
   out_1328488639911370205[73] = 0.0;
   out_1328488639911370205[74] = 0.0;
   out_1328488639911370205[75] = 0.0;
   out_1328488639911370205[76] = 0.0;
   out_1328488639911370205[77] = 0.0;
   out_1328488639911370205[78] = 0.0;
   out_1328488639911370205[79] = 0.0;
   out_1328488639911370205[80] = 1.0;
}
void f_fun(double *state, double dt, double *out_1337504084969012282) {
   out_1337504084969012282[0] = state[0];
   out_1337504084969012282[1] = state[1];
   out_1337504084969012282[2] = state[2];
   out_1337504084969012282[3] = state[3];
   out_1337504084969012282[4] = state[4];
   out_1337504084969012282[5] = dt*((-state[4] + (-center_to_front*stiffness_front*state[0] + center_to_rear*stiffness_rear*state[0])/(mass*state[4]))*state[6] - 9.8100000000000005*state[8] + stiffness_front*(-state[2] - state[3] + state[7])*state[0]/(mass*state[1]) + (-stiffness_front*state[0] - stiffness_rear*state[0])*state[5]/(mass*state[4])) + state[5];
   out_1337504084969012282[6] = dt*(center_to_front*stiffness_front*(-state[2] - state[3] + state[7])*state[0]/(rotational_inertia*state[1]) + (-center_to_front*stiffness_front*state[0] + center_to_rear*stiffness_rear*state[0])*state[5]/(rotational_inertia*state[4]) + (-pow(center_to_front, 2)*stiffness_front*state[0] - pow(center_to_rear, 2)*stiffness_rear*state[0])*state[6]/(rotational_inertia*state[4])) + state[6];
   out_1337504084969012282[7] = state[7];
   out_1337504084969012282[8] = state[8];
}
void F_fun(double *state, double dt, double *out_7989818514755867053) {
   out_7989818514755867053[0] = 1;
   out_7989818514755867053[1] = 0;
   out_7989818514755867053[2] = 0;
   out_7989818514755867053[3] = 0;
   out_7989818514755867053[4] = 0;
   out_7989818514755867053[5] = 0;
   out_7989818514755867053[6] = 0;
   out_7989818514755867053[7] = 0;
   out_7989818514755867053[8] = 0;
   out_7989818514755867053[9] = 0;
   out_7989818514755867053[10] = 1;
   out_7989818514755867053[11] = 0;
   out_7989818514755867053[12] = 0;
   out_7989818514755867053[13] = 0;
   out_7989818514755867053[14] = 0;
   out_7989818514755867053[15] = 0;
   out_7989818514755867053[16] = 0;
   out_7989818514755867053[17] = 0;
   out_7989818514755867053[18] = 0;
   out_7989818514755867053[19] = 0;
   out_7989818514755867053[20] = 1;
   out_7989818514755867053[21] = 0;
   out_7989818514755867053[22] = 0;
   out_7989818514755867053[23] = 0;
   out_7989818514755867053[24] = 0;
   out_7989818514755867053[25] = 0;
   out_7989818514755867053[26] = 0;
   out_7989818514755867053[27] = 0;
   out_7989818514755867053[28] = 0;
   out_7989818514755867053[29] = 0;
   out_7989818514755867053[30] = 1;
   out_7989818514755867053[31] = 0;
   out_7989818514755867053[32] = 0;
   out_7989818514755867053[33] = 0;
   out_7989818514755867053[34] = 0;
   out_7989818514755867053[35] = 0;
   out_7989818514755867053[36] = 0;
   out_7989818514755867053[37] = 0;
   out_7989818514755867053[38] = 0;
   out_7989818514755867053[39] = 0;
   out_7989818514755867053[40] = 1;
   out_7989818514755867053[41] = 0;
   out_7989818514755867053[42] = 0;
   out_7989818514755867053[43] = 0;
   out_7989818514755867053[44] = 0;
   out_7989818514755867053[45] = dt*(stiffness_front*(-state[2] - state[3] + state[7])/(mass*state[1]) + (-stiffness_front - stiffness_rear)*state[5]/(mass*state[4]) + (-center_to_front*stiffness_front + center_to_rear*stiffness_rear)*state[6]/(mass*state[4]));
   out_7989818514755867053[46] = -dt*stiffness_front*(-state[2] - state[3] + state[7])*state[0]/(mass*pow(state[1], 2));
   out_7989818514755867053[47] = -dt*stiffness_front*state[0]/(mass*state[1]);
   out_7989818514755867053[48] = -dt*stiffness_front*state[0]/(mass*state[1]);
   out_7989818514755867053[49] = dt*((-1 - (-center_to_front*stiffness_front*state[0] + center_to_rear*stiffness_rear*state[0])/(mass*pow(state[4], 2)))*state[6] - (-stiffness_front*state[0] - stiffness_rear*state[0])*state[5]/(mass*pow(state[4], 2)));
   out_7989818514755867053[50] = dt*(-stiffness_front*state[0] - stiffness_rear*state[0])/(mass*state[4]) + 1;
   out_7989818514755867053[51] = dt*(-state[4] + (-center_to_front*stiffness_front*state[0] + center_to_rear*stiffness_rear*state[0])/(mass*state[4]));
   out_7989818514755867053[52] = dt*stiffness_front*state[0]/(mass*state[1]);
   out_7989818514755867053[53] = -9.8100000000000005*dt;
   out_7989818514755867053[54] = dt*(center_to_front*stiffness_front*(-state[2] - state[3] + state[7])/(rotational_inertia*state[1]) + (-center_to_front*stiffness_front + center_to_rear*stiffness_rear)*state[5]/(rotational_inertia*state[4]) + (-pow(center_to_front, 2)*stiffness_front - pow(center_to_rear, 2)*stiffness_rear)*state[6]/(rotational_inertia*state[4]));
   out_7989818514755867053[55] = -center_to_front*dt*stiffness_front*(-state[2] - state[3] + state[7])*state[0]/(rotational_inertia*pow(state[1], 2));
   out_7989818514755867053[56] = -center_to_front*dt*stiffness_front*state[0]/(rotational_inertia*state[1]);
   out_7989818514755867053[57] = -center_to_front*dt*stiffness_front*state[0]/(rotational_inertia*state[1]);
   out_7989818514755867053[58] = dt*(-(-center_to_front*stiffness_front*state[0] + center_to_rear*stiffness_rear*state[0])*state[5]/(rotational_inertia*pow(state[4], 2)) - (-pow(center_to_front, 2)*stiffness_front*state[0] - pow(center_to_rear, 2)*stiffness_rear*state[0])*state[6]/(rotational_inertia*pow(state[4], 2)));
   out_7989818514755867053[59] = dt*(-center_to_front*stiffness_front*state[0] + center_to_rear*stiffness_rear*state[0])/(rotational_inertia*state[4]);
   out_7989818514755867053[60] = dt*(-pow(center_to_front, 2)*stiffness_front*state[0] - pow(center_to_rear, 2)*stiffness_rear*state[0])/(rotational_inertia*state[4]) + 1;
   out_7989818514755867053[61] = center_to_front*dt*stiffness_front*state[0]/(rotational_inertia*state[1]);
   out_7989818514755867053[62] = 0;
   out_7989818514755867053[63] = 0;
   out_7989818514755867053[64] = 0;
   out_7989818514755867053[65] = 0;
   out_7989818514755867053[66] = 0;
   out_7989818514755867053[67] = 0;
   out_7989818514755867053[68] = 0;
   out_7989818514755867053[69] = 0;
   out_7989818514755867053[70] = 1;
   out_7989818514755867053[71] = 0;
   out_7989818514755867053[72] = 0;
   out_7989818514755867053[73] = 0;
   out_7989818514755867053[74] = 0;
   out_7989818514755867053[75] = 0;
   out_7989818514755867053[76] = 0;
   out_7989818514755867053[77] = 0;
   out_7989818514755867053[78] = 0;
   out_7989818514755867053[79] = 0;
   out_7989818514755867053[80] = 1;
}
void h_25(double *state, double *unused, double *out_4719308262831683975) {
   out_4719308262831683975[0] = state[6];
}
void H_25(double *state, double *unused, double *out_7925067207885944174) {
   out_7925067207885944174[0] = 0;
   out_7925067207885944174[1] = 0;
   out_7925067207885944174[2] = 0;
   out_7925067207885944174[3] = 0;
   out_7925067207885944174[4] = 0;
   out_7925067207885944174[5] = 0;
   out_7925067207885944174[6] = 1;
   out_7925067207885944174[7] = 0;
   out_7925067207885944174[8] = 0;
}
void h_24(double *state, double *unused, double *out_4845689861133370824) {
   out_4845689861133370824[0] = state[4];
   out_4845689861133370824[1] = state[5];
}
void H_24(double *state, double *unused, double *out_8295969081844738880) {
   out_8295969081844738880[0] = 0;
   out_8295969081844738880[1] = 0;
   out_8295969081844738880[2] = 0;
   out_8295969081844738880[3] = 0;
   out_8295969081844738880[4] = 1;
   out_8295969081844738880[5] = 0;
   out_8295969081844738880[6] = 0;
   out_8295969081844738880[7] = 0;
   out_8295969081844738880[8] = 0;
   out_8295969081844738880[9] = 0;
   out_8295969081844738880[10] = 0;
   out_8295969081844738880[11] = 0;
   out_8295969081844738880[12] = 0;
   out_8295969081844738880[13] = 0;
   out_8295969081844738880[14] = 1;
   out_8295969081844738880[15] = 0;
   out_8295969081844738880[16] = 0;
   out_8295969081844738880[17] = 0;
}
void h_30(double *state, double *unused, double *out_2472240850023827821) {
   out_2472240850023827821[0] = state[4];
}
void H_30(double *state, double *unused, double *out_3604986524331990687) {
   out_3604986524331990687[0] = 0;
   out_3604986524331990687[1] = 0;
   out_3604986524331990687[2] = 0;
   out_3604986524331990687[3] = 0;
   out_3604986524331990687[4] = 1;
   out_3604986524331990687[5] = 0;
   out_3604986524331990687[6] = 0;
   out_3604986524331990687[7] = 0;
   out_3604986524331990687[8] = 0;
}
void h_26(double *state, double *unused, double *out_2529432417637017824) {
   out_2529432417637017824[0] = state[7];
}
void H_26(double *state, double *unused, double *out_4183563889011887950) {
   out_4183563889011887950[0] = 0;
   out_4183563889011887950[1] = 0;
   out_4183563889011887950[2] = 0;
   out_4183563889011887950[3] = 0;
   out_4183563889011887950[4] = 0;
   out_4183563889011887950[5] = 0;
   out_4183563889011887950[6] = 0;
   out_4183563889011887950[7] = 1;
   out_4183563889011887950[8] = 0;
}
void h_27(double *state, double *unused, double *out_7328394293464018495) {
   out_7328394293464018495[0] = state[3];
}
void H_27(double *state, double *unused, double *out_5779749836132415598) {
   out_5779749836132415598[0] = 0;
   out_5779749836132415598[1] = 0;
   out_5779749836132415598[2] = 0;
   out_5779749836132415598[3] = 1;
   out_5779749836132415598[4] = 0;
   out_5779749836132415598[5] = 0;
   out_5779749836132415598[6] = 0;
   out_5779749836132415598[7] = 0;
   out_5779749836132415598[8] = 0;
}
void h_29(double *state, double *unused, double *out_1168266387799721497) {
   out_1168266387799721497[0] = state[1];
}
void H_29(double *state, double *unused, double *out_3094755180017598503) {
   out_3094755180017598503[0] = 0;
   out_3094755180017598503[1] = 1;
   out_3094755180017598503[2] = 0;
   out_3094755180017598503[3] = 0;
   out_3094755180017598503[4] = 0;
   out_3094755180017598503[5] = 0;
   out_3094755180017598503[6] = 0;
   out_3094755180017598503[7] = 0;
   out_3094755180017598503[8] = 0;
}
void h_28(double *state, double *unused, double *out_6384884440562356060) {
   out_6384884440562356060[0] = state[0];
}
void H_28(double *state, double *unused, double *out_8177154197087129077) {
   out_8177154197087129077[0] = 1;
   out_8177154197087129077[1] = 0;
   out_8177154197087129077[2] = 0;
   out_8177154197087129077[3] = 0;
   out_8177154197087129077[4] = 0;
   out_8177154197087129077[5] = 0;
   out_8177154197087129077[6] = 0;
   out_8177154197087129077[7] = 0;
   out_8177154197087129077[8] = 0;
}
void h_31(double *state, double *unused, double *out_8356757791085706325) {
   out_8356757791085706325[0] = state[8];
}
void H_31(double *state, double *unused, double *out_7955713169762904602) {
   out_7955713169762904602[0] = 0;
   out_7955713169762904602[1] = 0;
   out_7955713169762904602[2] = 0;
   out_7955713169762904602[3] = 0;
   out_7955713169762904602[4] = 0;
   out_7955713169762904602[5] = 0;
   out_7955713169762904602[6] = 0;
   out_7955713169762904602[7] = 0;
   out_7955713169762904602[8] = 1;
}
#include <eigen3/Eigen/Dense>
#include <iostream>

typedef Eigen::Matrix<double, DIM, DIM, Eigen::RowMajor> DDM;
typedef Eigen::Matrix<double, EDIM, EDIM, Eigen::RowMajor> EEM;
typedef Eigen::Matrix<double, DIM, EDIM, Eigen::RowMajor> DEM;

void predict(double *in_x, double *in_P, double *in_Q, double dt) {
  typedef Eigen::Matrix<double, MEDIM, MEDIM, Eigen::RowMajor> RRM;

  double nx[DIM] = {0};
  double in_F[EDIM*EDIM] = {0};

  // functions from sympy
  f_fun(in_x, dt, nx);
  F_fun(in_x, dt, in_F);


  EEM F(in_F);
  EEM P(in_P);
  EEM Q(in_Q);

  RRM F_main = F.topLeftCorner(MEDIM, MEDIM);
  P.topLeftCorner(MEDIM, MEDIM) = (F_main * P.topLeftCorner(MEDIM, MEDIM)) * F_main.transpose();
  P.topRightCorner(MEDIM, EDIM - MEDIM) = F_main * P.topRightCorner(MEDIM, EDIM - MEDIM);
  P.bottomLeftCorner(EDIM - MEDIM, MEDIM) = P.bottomLeftCorner(EDIM - MEDIM, MEDIM) * F_main.transpose();

  P = P + dt*Q;

  // copy out state
  memcpy(in_x, nx, DIM * sizeof(double));
  memcpy(in_P, P.data(), EDIM * EDIM * sizeof(double));
}

// note: extra_args dim only correct when null space projecting
// otherwise 1
template <int ZDIM, int EADIM, bool MAHA_TEST>
void update(double *in_x, double *in_P, Hfun h_fun, Hfun H_fun, Hfun Hea_fun, double *in_z, double *in_R, double *in_ea, double MAHA_THRESHOLD) {
  typedef Eigen::Matrix<double, ZDIM, ZDIM, Eigen::RowMajor> ZZM;
  typedef Eigen::Matrix<double, ZDIM, DIM, Eigen::RowMajor> ZDM;
  typedef Eigen::Matrix<double, Eigen::Dynamic, EDIM, Eigen::RowMajor> XEM;
  //typedef Eigen::Matrix<double, EDIM, ZDIM, Eigen::RowMajor> EZM;
  typedef Eigen::Matrix<double, Eigen::Dynamic, 1> X1M;
  typedef Eigen::Matrix<double, Eigen::Dynamic, Eigen::Dynamic, Eigen::RowMajor> XXM;

  double in_hx[ZDIM] = {0};
  double in_H[ZDIM * DIM] = {0};
  double in_H_mod[EDIM * DIM] = {0};
  double delta_x[EDIM] = {0};
  double x_new[DIM] = {0};


  // state x, P
  Eigen::Matrix<double, ZDIM, 1> z(in_z);
  EEM P(in_P);
  ZZM pre_R(in_R);

  // functions from sympy
  h_fun(in_x, in_ea, in_hx);
  H_fun(in_x, in_ea, in_H);
  ZDM pre_H(in_H);

  // get y (y = z - hx)
  Eigen::Matrix<double, ZDIM, 1> pre_y(in_hx); pre_y = z - pre_y;
  X1M y; XXM H; XXM R;
  if (Hea_fun){
    typedef Eigen::Matrix<double, ZDIM, EADIM, Eigen::RowMajor> ZAM;
    double in_Hea[ZDIM * EADIM] = {0};
    Hea_fun(in_x, in_ea, in_Hea);
    ZAM Hea(in_Hea);
    XXM A = Hea.transpose().fullPivLu().kernel();


    y = A.transpose() * pre_y;
    H = A.transpose() * pre_H;
    R = A.transpose() * pre_R * A;
  } else {
    y = pre_y;
    H = pre_H;
    R = pre_R;
  }
  // get modified H
  H_mod_fun(in_x, in_H_mod);
  DEM H_mod(in_H_mod);
  XEM H_err = H * H_mod;

  // Do mahalobis distance test
  if (MAHA_TEST){
    XXM a = (H_err * P * H_err.transpose() + R).inverse();
    double maha_dist = y.transpose() * a * y;
    if (maha_dist > MAHA_THRESHOLD){
      R = 1.0e16 * R;
    }
  }

  // Outlier resilient weighting
  double weight = 1;//(1.5)/(1 + y.squaredNorm()/R.sum());

  // kalman gains and I_KH
  XXM S = ((H_err * P) * H_err.transpose()) + R/weight;
  XEM KT = S.fullPivLu().solve(H_err * P.transpose());
  //EZM K = KT.transpose(); TODO: WHY DOES THIS NOT COMPILE?
  //EZM K = S.fullPivLu().solve(H_err * P.transpose()).transpose();
  //std::cout << "Here is the matrix rot:\n" << K << std::endl;
  EEM I_KH = Eigen::Matrix<double, EDIM, EDIM>::Identity() - (KT.transpose() * H_err);

  // update state by injecting dx
  Eigen::Matrix<double, EDIM, 1> dx(delta_x);
  dx  = (KT.transpose() * y);
  memcpy(delta_x, dx.data(), EDIM * sizeof(double));
  err_fun(in_x, delta_x, x_new);
  Eigen::Matrix<double, DIM, 1> x(x_new);

  // update cov
  P = ((I_KH * P) * I_KH.transpose()) + ((KT.transpose() * R) * KT);

  // copy out state
  memcpy(in_x, x.data(), DIM * sizeof(double));
  memcpy(in_P, P.data(), EDIM * EDIM * sizeof(double));
  memcpy(in_z, y.data(), y.rows() * sizeof(double));
}




}
extern "C" {

void car_update_25(double *in_x, double *in_P, double *in_z, double *in_R, double *in_ea) {
  update<1, 3, 0>(in_x, in_P, h_25, H_25, NULL, in_z, in_R, in_ea, MAHA_THRESH_25);
}
void car_update_24(double *in_x, double *in_P, double *in_z, double *in_R, double *in_ea) {
  update<2, 3, 0>(in_x, in_P, h_24, H_24, NULL, in_z, in_R, in_ea, MAHA_THRESH_24);
}
void car_update_30(double *in_x, double *in_P, double *in_z, double *in_R, double *in_ea) {
  update<1, 3, 0>(in_x, in_P, h_30, H_30, NULL, in_z, in_R, in_ea, MAHA_THRESH_30);
}
void car_update_26(double *in_x, double *in_P, double *in_z, double *in_R, double *in_ea) {
  update<1, 3, 0>(in_x, in_P, h_26, H_26, NULL, in_z, in_R, in_ea, MAHA_THRESH_26);
}
void car_update_27(double *in_x, double *in_P, double *in_z, double *in_R, double *in_ea) {
  update<1, 3, 0>(in_x, in_P, h_27, H_27, NULL, in_z, in_R, in_ea, MAHA_THRESH_27);
}
void car_update_29(double *in_x, double *in_P, double *in_z, double *in_R, double *in_ea) {
  update<1, 3, 0>(in_x, in_P, h_29, H_29, NULL, in_z, in_R, in_ea, MAHA_THRESH_29);
}
void car_update_28(double *in_x, double *in_P, double *in_z, double *in_R, double *in_ea) {
  update<1, 3, 0>(in_x, in_P, h_28, H_28, NULL, in_z, in_R, in_ea, MAHA_THRESH_28);
}
void car_update_31(double *in_x, double *in_P, double *in_z, double *in_R, double *in_ea) {
  update<1, 3, 0>(in_x, in_P, h_31, H_31, NULL, in_z, in_R, in_ea, MAHA_THRESH_31);
}
void car_err_fun(double *nom_x, double *delta_x, double *out_8201292185101526311) {
  err_fun(nom_x, delta_x, out_8201292185101526311);
}
void car_inv_err_fun(double *nom_x, double *true_x, double *out_1905429883050947519) {
  inv_err_fun(nom_x, true_x, out_1905429883050947519);
}
void car_H_mod_fun(double *state, double *out_1328488639911370205) {
  H_mod_fun(state, out_1328488639911370205);
}
void car_f_fun(double *state, double dt, double *out_1337504084969012282) {
  f_fun(state,  dt, out_1337504084969012282);
}
void car_F_fun(double *state, double dt, double *out_7989818514755867053) {
  F_fun(state,  dt, out_7989818514755867053);
}
void car_h_25(double *state, double *unused, double *out_4719308262831683975) {
  h_25(state, unused, out_4719308262831683975);
}
void car_H_25(double *state, double *unused, double *out_7925067207885944174) {
  H_25(state, unused, out_7925067207885944174);
}
void car_h_24(double *state, double *unused, double *out_4845689861133370824) {
  h_24(state, unused, out_4845689861133370824);
}
void car_H_24(double *state, double *unused, double *out_8295969081844738880) {
  H_24(state, unused, out_8295969081844738880);
}
void car_h_30(double *state, double *unused, double *out_2472240850023827821) {
  h_30(state, unused, out_2472240850023827821);
}
void car_H_30(double *state, double *unused, double *out_3604986524331990687) {
  H_30(state, unused, out_3604986524331990687);
}
void car_h_26(double *state, double *unused, double *out_2529432417637017824) {
  h_26(state, unused, out_2529432417637017824);
}
void car_H_26(double *state, double *unused, double *out_4183563889011887950) {
  H_26(state, unused, out_4183563889011887950);
}
void car_h_27(double *state, double *unused, double *out_7328394293464018495) {
  h_27(state, unused, out_7328394293464018495);
}
void car_H_27(double *state, double *unused, double *out_5779749836132415598) {
  H_27(state, unused, out_5779749836132415598);
}
void car_h_29(double *state, double *unused, double *out_1168266387799721497) {
  h_29(state, unused, out_1168266387799721497);
}
void car_H_29(double *state, double *unused, double *out_3094755180017598503) {
  H_29(state, unused, out_3094755180017598503);
}
void car_h_28(double *state, double *unused, double *out_6384884440562356060) {
  h_28(state, unused, out_6384884440562356060);
}
void car_H_28(double *state, double *unused, double *out_8177154197087129077) {
  H_28(state, unused, out_8177154197087129077);
}
void car_h_31(double *state, double *unused, double *out_8356757791085706325) {
  h_31(state, unused, out_8356757791085706325);
}
void car_H_31(double *state, double *unused, double *out_7955713169762904602) {
  H_31(state, unused, out_7955713169762904602);
}
void car_predict(double *in_x, double *in_P, double *in_Q, double dt) {
  predict(in_x, in_P, in_Q, dt);
}
void car_set_mass(double x) {
  set_mass(x);
}
void car_set_rotational_inertia(double x) {
  set_rotational_inertia(x);
}
void car_set_center_to_front(double x) {
  set_center_to_front(x);
}
void car_set_center_to_rear(double x) {
  set_center_to_rear(x);
}
void car_set_stiffness_front(double x) {
  set_stiffness_front(x);
}
void car_set_stiffness_rear(double x) {
  set_stiffness_rear(x);
}
}

const EKF car = {
  .name = "car",
  .kinds = { 25, 24, 30, 26, 27, 29, 28, 31 },
  .feature_kinds = {  },
  .f_fun = car_f_fun,
  .F_fun = car_F_fun,
  .err_fun = car_err_fun,
  .inv_err_fun = car_inv_err_fun,
  .H_mod_fun = car_H_mod_fun,
  .predict = car_predict,
  .hs = {
    { 25, car_h_25 },
    { 24, car_h_24 },
    { 30, car_h_30 },
    { 26, car_h_26 },
    { 27, car_h_27 },
    { 29, car_h_29 },
    { 28, car_h_28 },
    { 31, car_h_31 },
  },
  .Hs = {
    { 25, car_H_25 },
    { 24, car_H_24 },
    { 30, car_H_30 },
    { 26, car_H_26 },
    { 27, car_H_27 },
    { 29, car_H_29 },
    { 28, car_H_28 },
    { 31, car_H_31 },
  },
  .updates = {
    { 25, car_update_25 },
    { 24, car_update_24 },
    { 30, car_update_30 },
    { 26, car_update_26 },
    { 27, car_update_27 },
    { 29, car_update_29 },
    { 28, car_update_28 },
    { 31, car_update_31 },
  },
  .Hes = {
  },
  .sets = {
    { "mass", car_set_mass },
    { "rotational_inertia", car_set_rotational_inertia },
    { "center_to_front", car_set_center_to_front },
    { "center_to_rear", car_set_center_to_rear },
    { "stiffness_front", car_set_stiffness_front },
    { "stiffness_rear", car_set_stiffness_rear },
  },
  .extra_routines = {
  },
};

ekf_lib_init(car)
